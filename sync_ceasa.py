# -*- coding: utf-8 -*-
"""
Sincronizador bidirecional Google Drive <-> OneDrive (Ceasa Minas).

Regras:
  - Arquivo novo/modificado em um lado -> copiado para o outro (vence o mais recente).
  - Arquivo apagado em um lado -> apagado no outro (vai antes para a pasta 'lixeira'
    ao lado do programa, organizada por data).
  - Arquivo apagado em um lado MAS modificado no outro depois da ultima
    sincronizacao -> a modificacao vence (o arquivo e restaurado).
  - O estado da ultima sincronizacao fica em 'sync_state.json' ao lado do programa;
    e ele que permite distinguir "arquivo novo" de "arquivo apagado".

Uso:
  sync_ceasa.exe             executa a sincronizacao
  sync_ceasa.exe --dry-run   apenas mostra o que seria feito, sem alterar nada

Um 'sync_config.json' opcional ao lado do programa permite trocar os caminhos:
  {"path_a": "...", "path_b": "..."}
"""

import json
import os
import shutil
import sys
import time
import unicodedata
from datetime import datetime, timedelta

# Console do Windows pode usar cp1252, que nao aceita todos os caracteres
# de nomes de arquivo (ex: acentos decompostos vindos de Mac).
if sys.stdout:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):
        pass

# ---------------------------------------------------------------- configuracao

DEFAULT_PATH_A = (r"G:\.shortcut-targets-by-id\1-UMW1hnuDN5UzddNnYPaguvsB-bg6hyC"
                  r"\Alex Nascimento\Alex Nascimento - Ceasa Minas")
DEFAULT_PATH_B = (r"C:\Users\alex.nascimento\OneDrive - Centrais De Abastecimento"
                  r" De Minas Gerais S A - Ceasaminas\Alex Nascimento - Ceasa Minas")

LABEL_A = "Google"
LABEL_B = "OneDrive"

MTIME_TOLERANCE = 3          # segundos de diferenca ainda considerados "iguais"
TRASH_KEEP_DAYS = 30         # lixeira: apaga de vez apos este prazo
LOCK_STALE_HOURS = 6         # trava de instancia considerada abandonada apos isto
LOG_MAX_BYTES = 2_000_000

IGNORE_NAMES = {"desktop.ini", "thumbs.db", ".ds_store", "sync_state.json",
                "sync_config.json"}
IGNORE_PREFIXES = ("~$",)
IGNORE_SUFFIXES = (".tmp", ".crdownload", ".partial", ".laccdb", ".lnk.tmp")
IGNORE_DIRS = {".tmp.drivedownload", ".tmp.driveupload", "$recycle.bin",
               "system volume information", ".sync", "lixeira"}


def program_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


PROG_DIR = program_dir()
STATE_FILE = os.path.join(PROG_DIR, "sync_state.json")
CONFIG_FILE = os.path.join(PROG_DIR, "sync_config.json")
LOG_FILE = os.path.join(PROG_DIR, "sync_ceasa.log")
TRASH_DIR = os.path.join(PROG_DIR, "lixeira")
LOCK_FILE = os.path.join(PROG_DIR, "sync_ceasa.lock")

# ------------------------------------------------------------------- utilidades


def lp(path):
    """Prefixo \\\\?\\ para suportar caminhos longos no Windows."""
    path = os.path.abspath(path)
    if path.startswith("\\\\?\\"):
        return path
    if path.startswith("\\\\"):
        return "\\\\?\\UNC" + path[1:]
    return "\\\\?\\" + path


class Log:
    def __init__(self, filepath, dry_run):
        self.dry = "[SIMULACAO] " if dry_run else ""
        if os.path.exists(filepath) and os.path.getsize(filepath) > LOG_MAX_BYTES:
            old = filepath + ".old"
            if os.path.exists(old):
                os.remove(old)
            os.replace(filepath, old)
        self.fh = open(filepath, "a", encoding="utf-8")

    def write(self, msg):
        line = "%s %s%s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                            self.dry, msg)
        try:
            print(line)
        except (OSError, UnicodeEncodeError):
            pass
        self.fh.write(line + "\n")
        self.fh.flush()

    def close(self):
        self.fh.close()


def keyof(rel):
    """Chave de comparacao: ignora caixa e forma de acentuacao (NFC vs NFD),
    para que 'Relatório.txt' criado no Mac e no Windows sejam o mesmo arquivo."""
    return unicodedata.normalize("NFC", rel).lower()


def is_ignored_file(name):
    low = name.lower()
    if low in IGNORE_NAMES:
        return True
    if any(low.startswith(p) for p in IGNORE_PREFIXES):
        return True
    if any(low.endswith(s) for s in IGNORE_SUFFIXES):
        return True
    return False


def scan_tree(root, log):
    """Retorna (files, dirs, erros).

    files: {chave_minuscula: (relpath_real, mtime, size)}
    dirs:  {chave_minuscula: relpath_real}
    """
    files, dirs = {}, {}
    errors = 0
    root_l = lp(root)
    for dirpath, dirnames, filenames in os.walk(root_l, onerror=lambda e: None):
        dirnames[:] = [d for d in dirnames if d.lower() not in IGNORE_DIRS]
        rel_dir = os.path.relpath(dirpath, root_l)
        if rel_dir != ".":
            dirs[keyof(rel_dir)] = rel_dir
        for name in filenames:
            if is_ignored_file(name):
                continue
            rel = name if rel_dir == "." else os.path.join(rel_dir, name)
            try:
                st = os.stat(os.path.join(dirpath, name))
            except OSError as exc:
                log.write("AVISO: nao consegui ler '%s': %s" % (rel, exc))
                errors += 1
                continue
            files[keyof(rel)] = (rel, st.st_mtime, st.st_size)
    return files, dirs, errors


def same_file(meta_a, meta_b):
    return (meta_a[2] == meta_b[2]
            and abs(meta_a[1] - meta_b[1]) <= MTIME_TOLERANCE)


def matches_state(meta, state_entry):
    if state_entry is None:
        return False
    return (meta[2] == state_entry["size"]
            and abs(meta[1] - state_entry["mtime"]) <= MTIME_TOLERANCE)


class Syncer:
    def __init__(self, path_a, path_b, dry_run, log):
        self.roots = {"A": path_a, "B": path_b}
        self.labels = {"A": LABEL_A, "B": LABEL_B}
        self.dry = dry_run
        self.log = log
        self.copied = self.deleted = self.errors = 0
        self.trash_batch = os.path.join(
            TRASH_DIR, datetime.now().strftime("%Y-%m-%d_%H%M%S"))

    def full(self, side, rel):
        return os.path.join(self.roots[side], rel)

    def copy(self, src_side, dst_side, rel, reason):
        src = self.full(src_side, rel)
        dst = self.full(dst_side, rel)
        self.log.write("COPIA  %-8s -> %-8s | %s (%s)" % (
            self.labels[src_side], self.labels[dst_side], rel, reason))
        if self.dry:
            return None
        try:
            os.makedirs(lp(os.path.dirname(dst)), exist_ok=True)
            shutil.copy2(lp(src), lp(dst))
            st = os.stat(lp(dst))
            self.copied += 1
            return {"mtime": st.st_mtime, "size": st.st_size}
        except OSError as exc:
            self.log.write("ERRO ao copiar '%s': %s" % (rel, exc))
            self.errors += 1
            return None

    def delete(self, side, rel, reason):
        src = self.full(side, rel)
        self.log.write("APAGA  %-8s             | %s (%s)" % (
            self.labels[side], rel, reason))
        if self.dry:
            return True
        try:
            dst = os.path.join(self.trash_batch, self.labels[side], rel)
            os.makedirs(lp(os.path.dirname(dst)), exist_ok=True)
            shutil.move(lp(src), lp(dst))
            self.deleted += 1
            return True
        except OSError as exc:
            self.log.write("ERRO ao apagar '%s': %s" % (rel, exc))
            self.errors += 1
            return False

    def make_dir(self, side, rel):
        self.log.write("PASTA  cria em %-8s    | %s" % (self.labels[side], rel))
        if self.dry:
            return
        try:
            os.makedirs(lp(self.full(side, rel)), exist_ok=True)
        except OSError as exc:
            self.log.write("ERRO ao criar pasta '%s': %s" % (rel, exc))
            self.errors += 1

    def remove_dir_if_empty(self, side, rel):
        try:
            os.rmdir(lp(self.full(side, rel)))
            self.log.write("PASTA  remove em %-8s  | %s" % (self.labels[side], rel))
            return True
        except OSError:
            return False


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data.get("files", {}), set(data.get("dirs", []))
    except (OSError, ValueError):
        return {}, set()


def save_state(files, dirs):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"files": files, "dirs": sorted(dirs)}, fh, indent=1)
    os.replace(tmp, STATE_FILE)


def clean_trash(log):
    if not os.path.isdir(TRASH_DIR):
        return
    cutoff = datetime.now() - timedelta(days=TRASH_KEEP_DAYS)
    for entry in os.listdir(TRASH_DIR):
        full = os.path.join(TRASH_DIR, entry)
        try:
            batch_date = datetime.strptime(entry[:10], "%Y-%m-%d")
        except ValueError:
            continue
        if batch_date < cutoff:
            try:
                shutil.rmtree(lp(full))
                log.write("LIXEIRA: removido lote antigo '%s'" % entry)
            except OSError as exc:
                log.write("AVISO: falha limpando lixeira '%s': %s" % (entry, exc))


def acquire_lock():
    if os.path.exists(LOCK_FILE):
        age_hours = (time.time() - os.path.getmtime(LOCK_FILE)) / 3600
        if age_hours < LOCK_STALE_HOURS:
            return False
        os.remove(LOCK_FILE)
    with open(LOCK_FILE, "w", encoding="utf-8") as fh:
        fh.write(str(os.getpid()))
    return True


def release_lock():
    try:
        os.remove(LOCK_FILE)
    except OSError:
        pass


def load_paths():
    path_a, path_b = DEFAULT_PATH_A, DEFAULT_PATH_B
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as fh:
                cfg = json.load(fh)
            path_a = cfg.get("path_a", path_a)
            path_b = cfg.get("path_b", path_b)
        except (OSError, ValueError):
            pass
    return path_a, path_b


def run_sync(dry_run):
    log = Log(LOG_FILE, dry_run)
    path_a, path_b = load_paths()
    log.write("===== INICIO | %s = %s | %s = %s" % (LABEL_A, path_a,
                                                    LABEL_B, path_b))

    # Se um dos lados estiver inacessivel (drive desmontado, sem rede), abortar:
    # prosseguir apagaria tudo do outro lado.
    for label, path in ((LABEL_A, path_a), (LABEL_B, path_b)):
        if not os.path.isdir(lp(path)):
            log.write("ERRO: pasta do %s inacessivel. Nada foi feito." % label)
            log.close()
            return 2

    state_files, state_dirs = load_state()
    first_run = not state_files and not os.path.exists(STATE_FILE)
    if first_run:
        log.write("Primeira execucao: apenas uniao dos dois lados, sem exclusoes.")

    files_a, dirs_a, err_a = scan_tree(path_a, log)
    files_b, dirs_b, err_b = scan_tree(path_b, log)
    log.write("Lidos: %s=%d arquivos, %s=%d arquivos"
              % (LABEL_A, len(files_a), LABEL_B, len(files_b)))

    # Se um lado esta VAZIO mas ja houve sincronizacao antes, algo esta errado
    # (ex: drive montado porem sem conteudo). Nao propagar exclusao em massa.
    if state_files and (not files_a or not files_b):
        empty = LABEL_A if not files_a else LABEL_B
        log.write("ERRO: lado %s vazio apos ja ter sido sincronizado. "
                  "Abortando por seguranca." % empty)
        log.close()
        return 2

    sync = Syncer(path_a, path_b, dry_run, log)
    new_state = {}

    for key in sorted(set(files_a) | set(files_b) | set(state_files)):
        in_a, in_b = files_a.get(key), files_b.get(key)
        st = state_files.get(key)

        if in_a and in_b:
            if same_file(in_a, in_b):
                new_state[key] = {"mtime": max(in_a[1], in_b[1]),
                                  "size": in_a[2]}
            else:
                if in_a[1] > in_b[1]:
                    src_meta, direction = in_a, ("A", "B")
                elif in_b[1] > in_a[1]:
                    src_meta, direction = in_b, ("B", "A")
                else:
                    # mesmo horario, tamanhos diferentes: vence quem mudou
                    # em relacao ao ultimo estado; em ultimo caso, vence A
                    if matches_state(in_b, st):
                        src_meta, direction = in_a, ("A", "B")
                    else:
                        src_meta, direction = in_b, ("B", "A")
                conflict = (st is not None
                            and not matches_state(in_a, st)
                            and not matches_state(in_b, st))
                reason = "conflito: vence o mais recente" if conflict \
                    else "atualizado"
                result = sync.copy(direction[0], direction[1],
                                   src_meta[0], reason)
                if result:
                    new_state[key] = result
                elif dry_run:
                    new_state[key] = {"mtime": src_meta[1], "size": src_meta[2]}
                elif st:
                    new_state[key] = st

        elif in_a and not in_b:
            if st and matches_state(in_a, st):
                if sync.delete("A", in_a[0], "apagado no %s" % LABEL_B):
                    pass  # some do estado
                else:
                    new_state[key] = st
            else:
                reason = ("novo" if st is None
                          else "apagado no %s mas modificado no %s: restaurado"
                          % (LABEL_B, LABEL_A))
                result = sync.copy("A", "B", in_a[0], reason)
                if result or dry_run:
                    new_state[key] = result or {"mtime": in_a[1],
                                                "size": in_a[2]}

        elif in_b and not in_a:
            if st and matches_state(in_b, st):
                if not sync.delete("B", in_b[0], "apagado no %s" % LABEL_A):
                    new_state[key] = st
            else:
                reason = ("novo" if st is None
                          else "apagado no %s mas modificado no %s: restaurado"
                          % (LABEL_A, LABEL_B))
                result = sync.copy("B", "A", in_b[0], reason)
                if result or dry_run:
                    new_state[key] = result or {"mtime": in_b[1],
                                                "size": in_b[2]}
        # sumiu dos dois lados: apenas sai do estado

    # ---- pastas (inclusive vazias) ----
    new_dirs = set()
    for key in sorted(set(dirs_a) | set(dirs_b)):
        rel_a, rel_b = dirs_a.get(key), dirs_b.get(key)
        if rel_a and rel_b:
            new_dirs.add(key)
        elif rel_a and key not in state_dirs:
            sync.make_dir("B", rel_a)
            new_dirs.add(key)
        elif rel_b and key not in state_dirs:
            sync.make_dir("A", rel_b)
            new_dirs.add(key)
    # pastas que existiam sincronizadas e sumiram de um lado: remover se vazias
    for key in sorted(state_dirs, key=len, reverse=True):
        rel_a, rel_b = dirs_a.get(key), dirs_b.get(key)
        if rel_a and not rel_b and not dry_run:
            if not sync.remove_dir_if_empty("A", rel_a):
                new_dirs.add(key)
        elif rel_b and not rel_a and not dry_run:
            if not sync.remove_dir_if_empty("B", rel_b):
                new_dirs.add(key)

    if not dry_run:
        save_state(new_state, new_dirs)
        clean_trash(log)

    log.write("===== FIM | copiados: %d | apagados: %d | erros: %d"
              % (sync.copied, sync.deleted, sync.errors + err_a + err_b))
    log.close()
    return 1 if (sync.errors + err_a + err_b) else 0


def main():
    dry_run = "--dry-run" in sys.argv
    if not acquire_lock():
        print("Outra sincronizacao ja esta em andamento. Saindo.")
        return 0
    try:
        return run_sync(dry_run)
    finally:
        release_lock()


if __name__ == "__main__":
    sys.exit(main())
