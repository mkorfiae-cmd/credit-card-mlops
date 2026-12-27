"""Запускать системным Python 3.12 из cleanup_local.ps1 или run_full_cycle.ps1."""
import argparse
import hashlib
import json
import os
from pathlib import Path
from urllib.parse import urlparse
import shutil
import socket
import subprocess
import sys
from datetime import datetime
from uuid import uuid4

SOURCE = Path(__file__).absolute().parents[1]
BRANCH = "main"
RAW = Path("data/raw/UCI_Credit_Card.csv")
# Включаем только выходы проекта. Все остальные файлы остаются на месте.
OUTPUTS = ("artifacts", "out", "logs", ".venv-05", ".venv-monitor", ".pytest_cache",
           ".coverage", "htmlcov", "__pycache__", "app/__pycache__", "src/__pycache__",
           "scripts/__pycache__", "tests/__pycache__", "tests/load/__pycache__",
           "monitoring/__pycache__", "dags/__pycache__", "docker/__pycache__")


def git(root, *args):
    return subprocess.check_output(["git", "--no-optional-locks", "-C", root, *args],
                                   encoding="utf-8").strip()


def physical(path):
    if path.is_symlink() or path.is_junction() or path.resolve() != path:
        raise ValueError(f"Недопустимая ссылка: {path}")


def revision(root):
    physical(root)
    if (Path(git(root, "rev-parse", "--show-toplevel")) != root
            or git(root, "branch", "--show-current") != BRANCH):
        raise ValueError(f"Проверьте корень проекта и ветку {BRANCH}")
    for name in ("dvc.yaml", "dvc.lock", str(RAW) + ".dvc", "scripts/check_airflow.py"):
        physical(root / name)
        if not (root / name).is_file():
            raise ValueError(f"Отсутствует {name}")
    changes = git(root, "status", "--porcelain")
    if changes:
        raise ValueError(f"Сначала сохраните изменения Git:\n{changes}")
    return git(root, "rev-parse", "HEAD")


def check_publication_files(root):
    # Выводим только имена файлов. Ключи и локальные данные не должны попасть в Git.
    private = (".env", ".env.*", "*/.env", "*/.env.*", "*.key", "*.pem", "*.kubeconfig",
               "*.tfstate*", "*.tfvars", "*.tfvars.json", "*.tfplan", "*.tfbackend",
               ".dvc/config.local", "data/raw/*.csv", "artifacts/", "out/", "secrets/",
               ".venv/", ".venv-05/", ".venv-monitor/")
    tracked = git(root, "ls-files", "--", *private)
    if tracked:
        raise ValueError(f"Проверьте отслеживаемые файлы перед публикацией:\n{tracked}")


def plan(root, names=OUTPUTS):
    tracked = git(root, "ls-files", "--", *names)
    if tracked:
        raise ValueError(f"В плане есть файлы Git:\n{tracked}")
    items = []
    for name in names:
        path = root / name
        physical(path)
        if path.exists():
            if (path / ".git").exists():
                raise ValueError(f"Вложенный репозиторий: {path}")
            items.append(path)
    return items


def archive(root, items, destination):
    # Перенос в пределах одного диска. При ошибке откатываем уже сделанные переносы.
    physical(destination)
    moved = []
    try:
        for path in items:
            physical(path)
            name = path.relative_to(root)
            if name.as_posix() not in OUTPUTS:
                raise ValueError(f"Неизвестный объект: {name}")
            target = destination / name
            physical(target)
            if target.exists():
                raise FileExistsError(target)
            target.parent.mkdir(parents=True, exist_ok=True)
            path.rename(target)
            moved.append((path, target))
    except BaseException:
        for path, target in reversed(moved):
            if not path.exists():
                target.rename(path)
        raise


def save(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    tmp.replace(path)


def checksum(path, algorithm="sha256"):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, algorithm).hexdigest()


def preflight(args, store):
    if sys.version_info[:2] != (3, 12) or sys.maxsize < 2**32:
        raise ValueError("Нужен 64-битный Python 3.12")
    if sys.prefix != sys.base_prefix or os.getenv("VIRTUAL_ENV"):
        raise ValueError("Откройте PowerShell без активного venv и выберите системный Python")
    if args.command == "cleanup":
        return
    if not (store / "files/md5").is_dir() or store.is_relative_to(SOURCE):
        raise ValueError(f"Проверьте внешний источник DVC: {store}")
    required = ["kubectl"]
    ports = [18081]
    if args.scope == "full":
        if not args.allow_incidents:
            raise ValueError("Full требует -AllowIncidents для учебного профиля credit-lab")
        required += ["docker", "minikube", "helm", "terraform", "trivy"]
        ports += [8000, 8080, 18000, 18080, 18082, 13000]
    missing = [tool for tool in required if not shutil.which(tool)]
    if missing:
        raise ValueError("Нет программ в PATH: " + ", ".join(missing))
    if args.scope == "full":
        platform = subprocess.check_output(["docker", "info", "--format", "{{.OSType}}"], text=True)
        if platform.strip() != "linux":
            raise ValueError("Включите Linux containers в Docker Desktop")
        subprocess.run(["docker", "compose", "version"], check=True)
        contexts = json.loads(subprocess.check_output(["kubectl", "config", "view", "-o", "json"]))
        for ctx in contexts.get("contexts") or []:
            if ctx["name"] == "credit-lab":
                name = ctx["context"]["cluster"]
                cluster = next(c["cluster"] for c in contexts["clusters"] if c["name"] == name)
                if name != "credit-lab" or urlparse(cluster["server"]).hostname not in ("127.0.0.1", "localhost"):
                    raise ValueError("Контекст credit-lab не соответствует локальному Minikube Windows")
    for port in ports:
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError as exc:
                raise RuntimeError(f"Освободите порт {port} перед запуском") from exc


class Cycle:
    def __init__(self, mode, args, sha, store):
        self.mode = mode
        self.args = args
        self.sha = sha
        self.store = store
        self.tag = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.run = SOURCE.parent / "cc-checks" / f"{mode}-{self.tag}"
        self.root = SOURCE if mode != "B" else SOURCE.parent / f"cc-fresh-{self.tag}"
        self.results = self.run / "results"
        self.before = self.run / "before"
        self.log = self.results / "execution.log"
        self.py = self.root / ".venv-05/Scripts/python.exe"
        self.monitor = self.root / ".venv-monitor/Scripts/python.exe"
        self.project = self.tag + "-" + uuid4().hex[:8]
        self.info = dict(project=self.project, mode=mode, scope=args.scope, root=str(self.root), run=str(self.run),
                         sha=sha, completed=[], status="started")

    def record(self, **updates):
        self.info.update(updates)
        save(self.run / "run.json", self.info)

    def stage(self, name):
        print(f"\n--- {name} ---", flush=True)
        if "stage" in self.info and not self.info.get("failed_stage"):
            self.info["completed"].append(self.info["stage"])
        self.record(stage=name)

    def cmd(self, *args, env=None, output=None, cwd=None):
        # Сохраняем вывод каждой команды, не печатаем переменные окружения.
        command = list(map(str, args))
        print(">", *command, flush=True)
        with self.log.open("ab") as log:
            log.write(("\n> " + " ".join(command) + "\n").encode())
            # Предупреждения оставляем в журнале, чтобы они не попали в JSON и список пакетов.
            log.flush()
            with subprocess.Popen(command, cwd=cwd or self.root, env=env, stdout=subprocess.PIPE,
                                  stderr=log if output is not None else subprocess.STDOUT) as proc:
                try:
                    for line in proc.stdout:
                        log.write(line)
                        if output is None:
                            print(line.decode("utf-8", "replace").rstrip(), flush=True)
                        else:
                            output.write(line)
                except BaseException:
                    proc.terminate()
                    raise
                if proc.wait():
                    raise subprocess.CalledProcessError(proc.returncode, command)

    def prepare(self):
        physical(self.run.parent)
        physical(self.run)
        if self.mode == "B" and os.path.lexists(self.root):
            raise FileExistsError(self.root)
        self.run.mkdir(parents=True)
        self.before.mkdir()
        self.results.mkdir()
        print("Каталог запуска:", self.run, flush=True)
        self.stage("Подготовка " + self.mode)
        if revision(SOURCE) != self.sha:
            raise ValueError("Изменилась ревизия исходной папки")
        if self.mode == "B":
            bundle = self.run / "source.bundle"
            self.cmd("git", "bundle", "create", bundle, BRANCH, cwd=SOURCE)
            self.cmd("git", "clone", "--single-branch", "--branch", BRANCH,
                     bundle, self.root, cwd=SOURCE)
            if revision(self.root) != self.sha or plan(self.root):
                raise ValueError("Неверная ревизия или непустой клон")
        shutil.copyfile(self.root / "dvc.lock", self.before / "dvc.lock")
        if self.mode != "B":
            items = plan(self.root)
            self.record(archived=[p.relative_to(self.root).as_posix() for p in items])
            archive(self.root, items, self.before)

    def environments(self):
        self.stage("Два новых окружения")
        for py, req, suffix in [(self.py, "requirements.txt", "05"),
                                (self.monitor, "requirements-monitor.txt", "monitor")]:
            self.cmd(sys.executable, "-m", "venv", py.parents[1])
            self.cmd(py, "-m", "pip", "install", "-q", "--upgrade", "pip")
            # Не компилируем при установке тысячи модулей, которые не используются в прогоне.
            if py == self.py:
                self.cmd(py, "-m", "pip", "install", "-q", "--no-compile", "--index-url",
                         "https://download.pytorch.org/whl/cpu", "torch==2.13.0")
            self.cmd(py, "-m", "pip", "install", "-q", "--no-compile", "-r", req)
            self.cmd(py, "-m", "pip", "check")
            with (self.results / f"packages-{suffix}.txt").open("wb") as out:
                self.cmd(py, "-m", "pip", "freeze", output=out)
        os.environ["PATH"] = str(self.py.parent) + os.pathsep + os.environ["PATH"]

    def dvc(self, *args):
        self.cmd(self.py, "-m", "dvc", *args)

    def check_dvc(self, name, *args):
        # DVC возвращает код 0 и при наличии изменений. Проверяем само содержимое ответа.
        path = self.results / f"dvc-{name}.json"
        with path.open("wb") as file:
            self.cmd(self.py, "-m", "dvc", "status", "--json", *args, output=file)
        if json.loads(path.read_bytes()) != {}:
            raise ValueError(f"DVC обнаружил расхождения: {path}")

    def train(self, reader, writer):
        self.stage("Получение исходного выпуска DVC")
        path = self.root / RAW
        physical(path)
        digest = subprocess.check_output(
            [self.py, "-c", "import yaml; print(yaml.safe_load(open('data/raw/UCI_Credit_Card.csv.dvc'))['outs'][0]['md5'])"],
            cwd=self.root, text=True).strip()
        self.record(data=digest)
        if path.exists() and checksum(path, "md5") != digest:
            raise ValueError("Локальный исходный CSV изменён")
        self.dvc("pull", "-r", reader)
        if checksum(path, "md5") != digest:
            raise ValueError("Неверный CSV из DVC")
        self.stage("Обучение, ONNX и CPU")
        self.dvc("repro", "--force", "--no-run-cache")
        self.check_dvc("trained")
        shutil.copyfile(self.root / "dvc.lock", self.results / "dvc.retrained.lock")
        (self.results / "lock-diff.txt").write_text(git(self.root, "diff", "--", "dvc.lock"),
                                                     encoding="utf-8")
        self.dvc("push", "-r", writer)
        self.check_dvc("store", "-c", "-r", writer)

    def test(self):
        self.stage("Pytest и API")
        self.cmd(self.py, "-m", "pytest", "-q", "-rs", f"--junitxml={self.results / 'pytest.xml'}")
        if self.args.scope == "full":
            from check_stack import containers
            containers(self)
        self.stage("Три нагрузочных теста API")
        for version in ("pd01", "v3", "v3-int8"):
            self.cmd(self.py, "scripts/check_k8s.py", "--version", version)
        self.stage("A/B и Evidently")
        self.cmd(self.py, "-m", "src.replay")
        self.cmd(self.monitor, "-m", "src.drift")
        monitoring = self.root / "artifacts/monitoring"
        window = (monitoring / "latest").read_text().strip()
        shutil.copyfile(monitoring / window / "report.json", self.results / "observed-report.json")
        self.stage("Переобучение из независимой очереди")
        env = dict(os.environ, RETRAIN_HOME=str(self.run / "manual"), DVC_REMOTE_URL=str(self.run / "store"))
        for cause in ("data", "drift"):
            for action in ("--enqueue", "--consume"):
                self.cmd(self.py, "-m", "src.retrain", cause, action, env=env)
        self.cmd(self.py, "-m", "src.retrain", "schedule", env=env)
        self.cmd(self.py, "scripts/check_retraining.py", env=env)
        if self.args.scope == "full":
            from check_stack import infrastructure
            infrastructure(self, window)
        else:
            self.stage("Сигнал Evidently без планировщика")
            self.cmd(self.monitor, "-m", "src.drift", "--simulate-drift", env=env)
            self.cmd(self.py, "-m", "src.retrain", "drift", "--consume", env=env)
            self.cmd(self.py, "scripts/check_retraining.py", env=env)

    def restore(self, reader):
        self.stage("Архив результатов и возврат исходной версии DVC")
        lock = self.root / "dvc.lock"
        physical(lock)
        if (git(self.root, "rev-parse", "HEAD") != self.sha
                or git(self.root, "branch", "--show-current") != BRANCH
                or git(self.root, "diff", "--cached", "--name-only")
                or set(git(self.root, "diff", "--name-only").splitlines()) - {"dvc.lock"}
                or checksum(lock) != checksum(self.results / "dvc.retrained.lock")):
            raise ValueError("Появились посторонние изменения. Автовосстановление отменено")
        self.cmd("git", "diff", "--check")
        archive(self.root, plan(self.root, ("artifacts", "out")), self.results)
        self.cmd("git", "restore", "--source=HEAD", "--worktree", "--", "dvc.lock")
        self.dvc("pull", "-r", reader)
        self.check_dvc("restored")
        if revision(self.root) != self.sha:
            raise ValueError("Ревизия изменилась")

    def execute(self):
        self.prepare()
        if self.mode == "Clean":
            self.record(status="archived")
            return
        (self.run / "store").mkdir()
        (self.run / "dvc-site").mkdir()
        os.environ.update(SOURCE_SHA=self.sha, DVC_STORE_PATH=str(self.run / "store"),
                          DVC_SITE_CACHE_DIR=str(self.run / "dvc-site"))
        self.environments()
        reader, writer = "source-" + self.tag, "run-" + self.tag
        self.dvc("remote", "add", "--local", reader, self.store)
        try:
            self.dvc("remote", "add", "--local", writer, self.run / "store")
            try:
                self.train(reader, writer)
                try:
                    self.test()
                except Exception:
                    # Оставляем данные ошибки в results, если все проверки безопасности пройдены.
                    failed_stage = self.info["stage"]
                    self.record(failed_stage=failed_stage)
                    try:
                        self.restore(reader)
                    finally:
                        self.record(stage=failed_stage)
                    raise
                self.restore(reader)
            finally:
                self.dvc("remote", "remove", "--local", writer)
        finally:
            self.dvc("remote", "remove", "--local", reader)
        if self.mode == "B":
            self.dvc("remote", "add", "--local", "-d", "localstore", self.store)
        self.stage("Проверка отчётов")
        from verify_results import verify
        summary = verify(self.run, create=True)
        save(self.results / "summary.json", summary)
        self.record(status="passed")
        print("Результаты:", self.results, flush=True)


def main():
    sys.stdout.reconfigure(errors="replace")
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["cleanup", "run"])
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--mode", choices=["existing", "clone", "both"], default="clone")
    parser.add_argument("--scope", choices=["core", "full"], default="full")
    parser.add_argument("--allow-incidents", action="store_true")
    parser.add_argument("--store", type=Path, default=SOURCE.parent / "credit-card-dvc-store")
    args = parser.parse_args()
    modes = {"existing": "A", "clone": "B", "both": "AB"}[args.mode]
    if args.command == "cleanup":
        modes = ["Clean"]
    store = args.store.resolve()
    sha = revision(SOURCE)
    print("Проект:", SOURCE, "\nGit:", sha, "\nРежим:", args.command, modes, args.scope)
    if "A" in modes or "Clean" in modes:
        print("Перенос в резерв:", *plan(SOURCE), sep="\n")
    if args.command == "run":
        check_publication_files(SOURCE)
        print("Проверены имена отслеживаемых файлов перед публикацией")
        print("Источник DVC:", store, "\nНовые окружения, DVC, ML, pytest, API, нагрузка, дрейф, переобучение")
        if args.scope == "full":
            print("Docker, Redis, credit-lab, HPA, откат, три инцидента, Airflow, Terraform и аудит")
    if not args.apply:
        print("Предпросмотр. Изменений нет. Для выполнения добавьте -Apply.")
        return

    # Настройки действуют только в дочерних процессах этого запуска.
    for key in ("MODEL_VERSION MODEL_DEVICE EXPERIMENT_ID EXPERIMENT_SALT EVENT_DB "
                "REDIS_HOST TEST_REDIS_PORT WINDOW_STATUS RETRAIN_HOME DELIVERY_REPOSITORY DELIVERY_TOKEN "
                "RELEASE_SIGNING_KEY AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN DVC_REMOTE_URL "
                "DVC_ENDPOINT_URL COMPOSE_FILE COMPOSE_PROJECT_NAME API_PORT WEB_PORT PYTHONPATH").split():
        os.environ.pop(key, None)
    os.environ.update(PYTHONUTF8="1", DVC_NO_ANALYTICS="1", COMPOSE_DISABLE_ENV_FILE="1",
                      OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1", EVIDENTLY_DO_NOT_TRACK="1")
    preflight(args, store)
    runs = []
    path = os.environ["PATH"]
    for mode in modes:
        os.environ["PATH"] = path
        cycle = Cycle(mode, args, sha, store)
        try:
            cycle.execute()
        except BaseException as error:
            if (cycle.run / "run.json").is_file() and cycle.info.get("stage"):
                cycle.record(status="failed", error=str(error))
                print("Остановлено:", cycle.info["stage"], "\nЖурнал:", cycle.log)
            raise
        runs.append(cycle.run)
    if len(runs) == 2:
        from verify_results import compare
        compare(*runs)
        if revision(SOURCE) != sha:
            raise ValueError("Исходный коммит изменился во время проверки")
        if args.scope == "full":
            print("Оба полных локальных прогона прошли. Проверенный SHA:", sha)
    print("Завершено:", *runs)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        sys.exit(f"Ошибка: {error}")
