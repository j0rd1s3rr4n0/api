"""Publish generated proxy snapshots without rewriting remote history."""

import fcntl
import os
import subprocess
from contextlib import contextmanager
from pathlib import Path, PurePosixPath


GIT = ("git", "-c", "core.commitGraph=false", "-c", "core.multiPackIndex=false")
PROTOCOLS = {"http", "https", "quic", "socks4", "socks4a", "socks5", "socks5h"}


def merge_proxy_lines(base, local, remote):
    def entries(content):
        return {line.strip() for line in content.splitlines() if line.strip()}

    base, local, remote = map(entries, (base, local, remote))
    # Keep concurrent additions. A removal on either side expires a base entry.
    merged = (local & remote) | ((local | remote) - base)
    return "".join(f"{line}\n" for line in sorted(merged))


def is_proxy_list(name):
    if name in {"proxy/http.txt", "proxy/results/candidates.txt", "proxy/results/valid.txt"}:
        return True
    path = PurePosixPath(name)
    return path.suffix == ".txt" and path.stem in PROTOCOLS and (
        name.startswith("proxy/results/classified/")
        or name.startswith("proxy/proxieslist/")
    )


class GitPublication:
    def __init__(self, directory):
        self.root = Path(directory).resolve()
        self.root = Path(self.ejecutar("rev-parse", "--show-toplevel").stdout.strip())

    def ejecutar(self, *args, check=True):
        result = subprocess.run(
            [*GIT, *args], cwd=self.root, text=True,
            encoding="utf-8", capture_output=True,
            env={**os.environ, "LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0"},
        )
        if check and result.returncode:
            raise RuntimeError(f"git {args[0]} falló: {(result.stderr or result.stdout).strip()}")
        return result

    def require_ready(self):
        if self.ejecutar("branch", "--show-current").stdout.strip() != "main":
            raise RuntimeError("La publicación requiere la rama main.")
        if self.ejecutar("ls-files", "-u").stdout or any(
            Path(self.ejecutar("rev-parse", "--path-format=absolute", "--git-path", name).stdout.strip()).exists()
            for name in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply")
        ):
            raise RuntimeError("Hay una operación Git pendiente. Resuélvela antes de publicar.")

    @contextmanager
    def session(self):
        common = Path(self.ejecutar("rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip())
        with (common / "proxy-publication.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.require_ready()
            stash = None
            if self.ejecutar("status", "--porcelain", "--untracked-files=all").stdout:
                before = self.ejecutar("stash", "list", "-1", "--format=%H").stdout
                self.ejecutar("stash", "push", "--include-untracked", "-m", "Publicación de proxies")
                after = self.ejecutar("stash", "list", "-1", "--format=%H").stdout
                if not after or before == after:
                    raise RuntimeError("No se pudo identificar el nuevo stash.")
                stash = after.strip()
                print(f"Cambios locales guardados en {stash}.", flush=True)
            try:
                self.sync()
                yield self
            finally:
                # A failed generator can leave uncommitted outputs. Keep the
                # stash intact rather than applying it over those files.
                if stash:
                    if self.ejecutar("status", "--porcelain").stdout:
                        print(f"Cambios locales conservados en el stash {stash}.", flush=True)
                    else:
                        self.ejecutar("stash", "apply", "--index", stash)
                        entries = self.ejecutar("stash", "list", "--format=%gd %H").stdout.splitlines()
                        matches = [ref for ref, oid in (line.split() for line in entries) if oid == stash]
                        if len(matches) == 1:
                            self.ejecutar("stash", "drop", matches[0])

    def sync(self):
        self.ejecutar("fetch", "--no-auto-gc", "origin", "refs/heads/main")
        remote = self.ejecutar("rev-parse", "FETCH_HEAD").stdout.strip()
        result = self.ejecutar("merge", "--no-edit", "--no-autostash", "--ff", remote, check=False)
        if result.returncode == 0:
            return

        changes = self.ejecutar("diff", "--name-status", "--diff-filter=U", "-z").stdout.split("\0")[:-1]
        paths = changes[1::2]
        merge_head = self.ejecutar("rev-parse", "--verify", "-q", "MERGE_HEAD", check=False)
        if merge_head.returncode:
            raise RuntimeError(f"git merge falló: {(result.stderr or result.stdout).strip()}")
        try:
            if not paths or any(not is_proxy_list(path) for path in paths):
                raise RuntimeError(f"Conflictos fuera de las listas: {', '.join(paths)}")
            for path in paths:
                stages = self.ejecutar("ls-files", "-u", "--", path).stdout.splitlines()
                if any(line.split()[0] != "100644" for line in stages):
                    raise RuntimeError(f"Modo de archivo inesperado en {path}")
                versions = {}
                for line in stages:
                    _, oid, stage = line.split("\t", 1)[0].split()
                    versions[stage] = self.ejecutar("cat-file", "blob", oid).stdout
                merged = merge_proxy_lines(*(versions.get(stage, "") for stage in ("1", "2", "3")))
                destination = self.root / path
                if merged or ("2" in versions and "3" in versions):
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    destination.write_text(merged, encoding="utf-8")
                    self.ejecutar("add", "--", path)
                else:
                    self.ejecutar("rm", "--", path)
            self.ejecutar("commit", "--no-edit")
        except Exception:
            self.ejecutar("merge", "--abort")
            raise

    def publish(self, files, message):
        paths = [str(Path(path).resolve().relative_to(self.root)) for path in files]
        self.ejecutar("add", "-A", "--", *paths)
        if self.ejecutar("diff", "--cached", "--name-only", "--", *paths).stdout:
            self.ejecutar("commit", "--only", "-m", message, "--", *paths)
        for attempt in range(3):
            result = self.ejecutar("push", "--porcelain", "origin", "HEAD:refs/heads/main", check=False)
            if result.returncode == 0:
                return
            if attempt == 2 or not any(
                "[rejected]" in line and line.rstrip().endswith(("(non-fast-forward)", "(fetch first)"))
                for line in result.stdout.splitlines()
            ):
                raise RuntimeError(f"git push falló: {(result.stderr or result.stdout).strip()}")
            self.sync()
