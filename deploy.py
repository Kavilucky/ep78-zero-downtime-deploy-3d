"""Blue-Green на одном Linux VPS. Контроллер не удаляет контейнеры и не останавливает активный слот."""
import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PORTS = {"blue": 18081, "green": 18082}
PROXY_PORT = 8080
CHECKS = 3
IMAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:@-]{0,254}\Z")
WORKERS = r"""for x in /proc/[0-9]*; do
  cmd=$(tr '\000' ' ' < "$x/cmdline" 2>/dev/null) || continue
  case "$cmd" in
    "nginx: worker process"*) start=$(awk '{print $22}' "$x/stat" 2>/dev/null) || continue
      printf '%s:%s\n' "${x##*/}" "$start";;
  esac
done"""


class DeployError(RuntimeError):
    pass


def other(slot):
    return "green" if slot == "blue" else "blue"


def atomic(path, text):
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


@contextmanager
def deployment_lock(runtime):
    import fcntl  # На VPS под Linux.
    runtime.mkdir(exist_ok=True)
    with (runtime / "deploy.lock").open("a") as f:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise DeployError("Другой деплой уже выполняется.") from exc
        yield


class Backend:
    def __init__(self, root=ROOT):
        self.root = root
        self.runtime = root / "runtime"
        self.state_file = self.runtime / "state.json"

    def compose(self, *args, env=None):
        result = subprocess.run(
            ["docker", "compose", "-f", str(self.root / "compose.yml"), *args],
            cwd=self.root, env=env, capture_output=True, text=True, timeout=600,
        )
        if result.returncode:
            raise DeployError(f"Compose: {' '.join(args)}\n{result.stderr.strip()}")
        return result.stdout.strip()

    def state(self):
        if not self.state_file.exists():
            raise DeployError("Состояние отсутствует. Сначала bootstrap.")
        data = json.loads(self.state_file.read_text(encoding="utf-8"))
        if data.get("active") not in PORTS:
            raise DeployError("Повреждено состояние active.")
        return data

    def save(self, data):
        atomic(self.state_file, json.dumps(data, indent=2) + "\n")

    def config(self, slot):
        atomic(self.runtime / "upstream.conf", f"server 127.0.0.1:{PORTS[slot]};\n")

    def start(self, slot, image):
        if not IMAGE.fullmatch(image):
            raise DeployError("Недопустимое имя Docker-образа.")
        env = dict(os.environ, **{f"{slot.upper()}_IMAGE": image})
        self.compose("up", "-d", "--no-deps", "--force-recreate", slot, env=env)

    def stop(self, slot):
        self.compose("stop", "-t", "40", slot)

    def proxy_start(self):
        self.compose("up", "-d", "--no-deps", "proxy")

    def proxy_exists(self):
        return bool(self.compose("ps", "-a", "-q", "proxy"))

    def workers(self):
        # Контейнер и PID/starttime идентифицируют поколение рабочих процессов.
        cid = self.compose("ps", "-q", "proxy")
        if not cid:
            raise DeployError("Nginx не запущен.")
        output = self.compose("exec", "-T", "proxy", "sh", "-c", WORKERS)
        return {f"{cid}:{line}" for line in output.splitlines() if re.fullmatch(r"\d+:\d+", line)}

    def reload(self):
        self.compose("exec", "-T", "proxy", "nginx", "-t")
        self.compose("exec", "-T", "proxy", "nginx", "-s", "reload")

    def query(self, port, path):
        # Не используем прокси переменных окружения для локальных проверок.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(f"http://127.0.0.1:{port}{path}", timeout=2) as response:
                if response.status == 200:
                    return json.loads(response.read(16384))
        except (OSError, ValueError, urllib.error.URLError):
            pass
        return {}

    def ready(self, slot, via_proxy=False):
        port = PROXY_PORT if via_proxy else PORTS[slot]
        result = self.query(port, "/health")
        return result.get("ready") is True and result.get("slot") == slot

    def active_count(self, slot):
        result = self.query(PORTS[slot], "/active")
        n = result.get("active")
        return n if result.get("slot") == slot and type(n) is int and n >= 0 else None


def consecutive(predicate, timeout, checks=CHECKS, interval=1):
    """Любая неудача сбрасывает серию. Таймаут проверок конечен."""
    end = time.monotonic() + timeout
    streak = 0
    while time.monotonic() < end:
        streak = streak + 1 if predicate() else 0
        if streak >= checks:
            return True
        time.sleep(interval)
    return False


class Controller:
    def __init__(self, backend, readiness=90, drain=180):
        self.b = backend
        self.readiness = readiness
        self.drain = drain

    def require_ready(self, slot, via_proxy=False):
        if not consecutive(lambda: self.b.ready(slot, via_proxy), self.readiness):
            raise DeployError(f"{slot}: нет трех успешных проверок готовности подряд.")

    def bootstrap(self, image):
        if self.b.state_file.exists() or self.b.proxy_exists():
            raise DeployError("Bootstrap разрешен только для нового стенда.")
        self.b.start("blue", image)
        self.require_ready("blue")
        self.b.config("blue")
        self.b.proxy_start()
        self.require_ready("blue", True)
        self.b.save({"active": "blue", "pending": None})

    def deploy(self, image):
        state = self.b.state()
        if state.get("pending"):
            raise DeployError("Незавершенное переключение. Используйте resume или rollback.")
        source = state["active"]
        self.require_ready(source, True)
        target = other(source)
        self.b.start(target, image)
        self.require_ready(target)
        state["pending"] = {"source": source, "target": target, "workers": []}
        self.b.save(state)
        self.finish(state, target)

    def finish(self, state, target):
        pending = state["pending"]
        if target not in (pending["source"], pending["target"]):
            raise DeployError("Некорректная цель восстановления.")
        self.require_ready(target)
        # До изменения конфига фиксируем ВСЕ предыдущие поколения.
        before = self.b.workers()
        if not before:
            raise DeployError("Не удалось определить воркеры Nginx; контейнеры сохранены.")
        pending["workers"] = sorted(set(pending["workers"]) | before)
        pending["target_selected"] = target
        self.b.save(state)
        self.b.config(target)
        self.b.reload()
        self.require_ready(target, True)
        retiring = other(target)
        old_workers = set(pending["workers"])

        def drained():
            return (
                self.b.ready(target, True)
                and not (self.b.workers() & old_workers)
                and self.b.active_count(retiring) == 0
            )

        if not consecutive(drained, self.drain):
            raise DeployError("Drain не подтвержден: оба контейнера сохранены. Используйте resume или rollback.")
        # Если процесс завершился после stop, resume должен уметь закончить транзакцию.
        pending["drained"] = target
        self.b.save(state)
        self.b.stop(retiring)
        self.b.save({"active": target, "pending": None})

    def recover(self, rollback=False):
        state = self.b.state()
        pending = state.get("pending")
        if not pending:
            raise DeployError("Нет незавершенного переключения.")
        target = pending["source"] if rollback else pending.get("target_selected", pending["target"])
        if pending.get("drained") == target and not rollback:
            # Контейнер уже мог быть остановлен до финальной записи состояния.
            self.require_ready(target, True)
            if self.b.workers() & set(pending["workers"]):
                raise DeployError("Старое поколение все еще работает.")
            self.b.stop(other(target))
            self.b.save({"active": target, "pending": None})
        else:
            self.finish(state, target)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["bootstrap", "deploy", "resume", "rollback", "status"])
    parser.add_argument("image", nargs="?")
    parser.add_argument("--readiness", type=int, default=90)
    parser.add_argument("--drain", type=int, default=180)
    args = parser.parse_args()
    if (args.action in ("bootstrap", "deploy")) != bool(args.image):
        parser.error("Укажите образ только для bootstrap/deploy.")
    if min(args.readiness, args.drain) < 5:
        parser.error("Таймаут должен быть от 5 секунд.")
    backend = Backend()
    try:
        with deployment_lock(backend.runtime):
            controller = Controller(backend, args.readiness, args.drain)
            if args.action == "bootstrap":
                controller.bootstrap(args.image)
            elif args.action == "deploy":
                controller.deploy(args.image)
            elif args.action == "resume":
                controller.recover()
            elif args.action == "rollback":
                controller.recover(rollback=True)
            else:
                print(json.dumps(backend.state(), indent=2, ensure_ascii=False))
                return 0
        print("Операция завершена.")
        return 0
    except (DeployError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print(f"Операция прервана: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
