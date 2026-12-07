"""Run the isolated Goldbach certificate lane on a root-only Unix socket."""

import argparse
import json
import logging
import os
import re
import shutil
import signal
import socketserver
import sqlite3
import stat
import tempfile
from contextlib import closing
from pathlib import Path

import kproof_certificate as certificate
import kproof_sidecar as sidecar
import lean_dep_cache
from verify_proof import IMAGE, PROOF_CPUS, KProofWorker
from verdict_manifest import module_path

SNAPSHOT = re.compile(r"[a-f0-9]{40}(?:-stage-[A-Za-z0-9_]{1,48})?")
IDENTITY = re.compile(rb"([1-9][0-9]{0,18}) ([1-9][0-9]{0,8})\n")
DEPS_CACHE = Path("/var/cache/goldbach-lean-deps")
TRUSTED_KPROOF_CACHE = Path(os.environ.get("GOLDBACH_TRUSTED_KPROOF_CACHE",
                                           "/var/lib/goldbach-ci-cache-mirror/trusted-kproofs"))
NATIVE_KPROOF_CPUS = int(os.environ.get("GOLDBACH_NATIVE_KPROOF_CPUS", "8"))


class ReplayDeadline(BaseException):
    pass


def expire(_number, _frame):
    raise ReplayDeadline()


def stop(_number, _frame):
    raise KeyboardInterrupt


def trusted_file(path, max_size):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022 or info.st_size > max_size:
        raise ValueError("A certificate input is not an authorized staged file")
    return path


def authoritative_keys(dependencies, work, project):
    if not dependencies:
        return []
    profile = f"goldbach-olean-v2:{IMAGE}:{PROOF_CPUS}".encode()
    if hasattr(lean_dep_cache, "PinnedInputs"):
        context = lean_dep_cache.PinnedInputs.read(project, work).digest(profile)
    else:
        context = lean_dep_cache.context(project, work, profile)
    keys = {}
    for name in dependencies:
        source = (project / module_path(name)).read_bytes()
        keys[name] = lean_dep_cache.key(context, name, source, keys)
    return list(keys.values())


def native_dependency_keys(dependencies, work, project, toolchain, *, cpus=NATIVE_KPROOF_CPUS):
    if not dependencies or not hasattr(lean_dep_cache, "native_build_id"):
        return []
    profile = lean_dep_cache.native_build_id(toolchain, cpus)
    context = lean_dep_cache.context(project, work, profile)
    keys = {}
    for name in dependencies:
        source = (project / module_path(name)).read_bytes()
        keys[name] = lean_dep_cache.key(context, name, source, keys)
    return list(keys.values())


def resolve_trusted_kproof(main_key, native_key=None, content_key=None):
    """Resolve a dependency .kproof from local DEPS_CACHE or promoted TRUSTED_KPROOF_CACHE."""
    candidates = [DEPS_CACHE / f"{main_key}.kproof"]
    if content_key is not None:
        candidates.append(TRUSTED_KPROOF_CACHE / f"{content_key}.kproof")
    if native_key is not None:
        candidates.append(TRUSTED_KPROOF_CACHE / f"{native_key}.kproof")
    candidates.append(TRUSTED_KPROOF_CACHE / f"{main_key}.kproof")
    last_error = None
    for candidate in candidates:
        if not candidate.exists() and not candidate.is_symlink():
            continue
        try:
            return trusted_file(candidate, certificate.MAX_CERTIFICATE_BYTES)
        except (OSError, ValueError) as exc:
            last_error = exc
    if last_error is not None:
        raise last_error
    raise FileNotFoundError(f"Trusted dependency certificate unavailable for {main_key}")


class WarmKProofWorker(KProofWorker):
    def prepare_dependencies(self, dependencies, work, project, toolchain, ownership_check, req_dir):
        staged = []
        main_keys = authoritative_keys(dependencies, work, project)
        try:
            native_keys = native_dependency_keys(dependencies, work, project, toolchain)
        except (OSError, ValueError):
            native_keys = [None] * len(main_keys)
        if len(native_keys) != len(main_keys):
            native_keys = [None] * len(main_keys)
        for index, (name, main_key, native_key) in enumerate(zip(dependencies, main_keys, native_keys)):
            content_key = None
            if hasattr(lean_dep_cache, "kproof_content_key"):
                try:
                    source = (project / module_path(name)).read_bytes()
                    content_key = lean_dep_cache.kproof_content_key(toolchain, name, source)
                except (OSError, ValueError):
                    content_key = None
            origin = resolve_trusted_kproof(main_key, native_key, content_key)
            target = req_dir / f"dep_{index}.kproof"
            shutil.copyfile(origin, target)
            target.chmod(0o444)
            staged.append(f"/stage/{req_dir.name}/{target.name}")
        return staged

    _prepare_dep_kproofs = prepare_dependencies


class Lane:
    def __init__(self, options):
        self.options = options
        self.worker = WarmKProofWorker(options.socket.parent / "kernel")

    def decision(self, context, run, attempt):
        options = self.options
        incoming = options.state / "inbox" / f"{run}.{attempt}"
        try:
            info = incoming.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                raise ValueError("The certificate inbox is not controlled by CI")
            package = json.loads(trusted_file(incoming / "delivery.json", 4096).read_bytes())
            name = package["snapshot"]
            if not SNAPSHOT.fullmatch(name):
                raise ValueError("Invalid pinned proof snapshot")
            base = (options.proof_bases / name).resolve(strict=True)
            if base.parent != options.proof_bases:
                raise ValueError("Proof snapshot is outside the configured store")
            revision = (base / "PROOF_MERGE_REVISION").read_text().strip()
            catalogue = (base / "CATALOGUE_REVISION").read_text().strip()

            with tempfile.TemporaryDirectory(prefix="guarded-", dir=options.state) as raw:
                work = Path(raw)
                for leaf in certificate.PREPARED_FILES:
                    cap = certificate.MAX_SOURCE_BYTES if leaf == "proof.lean" else 65_536
                    shutil.copyfile(trusted_file(incoming / leaf, cap), work / leaf)
                candidate = work / "proof.kproof"
                shutil.copyfile(trusted_file(incoming / candidate.name, certificate.MAX_CERTIFICATE_BYTES), candidate)
                expected = certificate.expected(context["job"], context["attempt"], context["request_sha256"],
                                                work, base, revision, catalogue)
                if expected != context:
                    return {"status": "fallback", "reason": "pinned_context_mismatch"}
                file = "lean/" + module_path(context["module"])
                salt = trusted_file(options.audit_salt, 128).read_bytes()

                def replay():
                    try:
                        return self.worker.verify_kproof(file, work, base / "lean", options.toolchain,
                                                         options.ownership_check)
                    except Exception as error:
                        logging.warning("Certificate replay error for run %s (%s, code=%s)", run,
                                        type(error).__name__, getattr(error, "returncode", None))
                        raise

                return certificate.evaluate(
                    expected, package["worker"], package["signature"], candidate, options.policy, replay, audit_salt=salt,
                )
        except (ValueError, OSError, KeyError, TypeError):
            return {"status": "fallback", "reason": "staged_inputs_unavailable"}

    def receive(self, run, attempt):
        with closing(sqlite3.connect(self.options.database, timeout=3)) as db:
            _, _, payload, _, _ = sidecar.registration(db, run, attempt)
            context = json.loads(payload)

            def bounded():
                signal.alarm(54)
                try:
                    return self.decision(context, run, attempt)
                except ReplayDeadline:
                    return {"status": "fallback", "reason": "certificate_timeout"}
                finally:
                    signal.alarm(0)

            return sidecar.consume(db, run=run, attempt=attempt, context=context, verify_delivery=bounded)


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(5)
        match = IDENTITY.fullmatch(self.rfile.readline(42))
        if match is None:
            return
        try:
            result = self.server.lane.receive(int(match[1]), int(match[2]))
        except (OSError, ValueError, sqlite3.Error):
            result = {"status": "not_admitted"}
        self.wfile.write(certificate.encoded(result) + b"\n")


class Server(socketserver.UnixStreamServer):
    def service_actions(self):
        try:
            certificate.trusted_policy(self.lane.options.policy)
        except (OSError, ValueError, TypeError):
            self.lane.worker.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("state", "database", "socket", "proof-bases", "toolchain", "ownership-check", "policy", "audit-salt"):
        parser.add_argument("--" + field, type=Path, required=True)
    args = parser.parse_args()
    args.proof_bases = args.proof_bases.resolve(strict=True)
    lane = Lane(args)
    signal.signal(signal.SIGALRM, expire)
    signal.signal(signal.SIGTERM, stop)
    os.umask(0o077)
    try:
        with Server(str(args.socket), Handler) as server:
            server.lane = lane
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        lane.worker.close()
        args.socket.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
