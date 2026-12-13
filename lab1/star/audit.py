"""Проверки доступа на временной копии стенда nginx. Запуск: python3 lab1/star/audit.py."""
import json
import os
import secrets
import shutil
import socket
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

LAB = Path(__file__).resolve().parents[1]


def prepare(root, http_port, https_port, password):
    for source, target in (("frontend", "notes"), ("content/docs", "docs"),
                           ("content/admin", "admin"), ("second", "second")):
        shutil.copytree(LAB / source, root / target)
    (root / "docs/.lab-check").write_text("PRIVATE_TEST_MARKER")
    (root / "outside.txt").write_text("OUTSIDE_DOCS_MARKER")
    shutil.copy(LAB / "nginx/proxy-api.conf", root)
    shutil.copy(LAB / "nginx/star-enabled.conf", root)
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=notes.test", "-addext", "subjectAltName=DNS:notes.test,DNS:second.test",
                    "-keyout", str(root / "tls/lab1.key"), "-out", str(root / "tls/lab1.crt")],
                   capture_output=True, check=True)
    hashed = subprocess.check_output(["openssl", "passwd", "-apr1", "-stdin"],
                                     input=password + "\n", text=True)
    (root / ".htpasswd").write_text("labadmin:" + hashed)

    # На одноразовом стенде меняются пути и порты. Маршруты берутся из конфига лабы.
    conf = (LAB / "nginx/nginx.conf").read_text()
    for old, new in (("/etc/nginx/lab1/", f"{root}/"), ("/srv/lab1/", f"{root}/"),
                     ("/run/nginx.pid", f"{root}/nginx.pid"), ("/var/log/nginx/", f"{root}/"),
                     ("/etc/nginx/mime.types", os.getenv("NGINX_MIME_TYPES", "/etc/nginx/mime.types")),
                     ("127.0.0.1:80", f"127.0.0.1:{http_port}"),
                     ("127.0.0.1:443", f"127.0.0.1:{https_port}")):
        conf = conf.replace(old, new)
    temp_paths = "\n".join(f"    {name}_temp_path {root}/tmp-{name};"
                           for name in ("client_body", "proxy", "fastcgi", "uwsgi", "scgi"))
    (root / "nginx.conf").write_text(conf.replace("http {", "http {\n" + temp_paths))


def get(root, port, host, path, user=None):
    cmd = ["curl", "-sS", "--path-as-is", "--noproxy", "*", "--max-time", "5", "--cacert", str(root / "tls/lab1.crt"),
           "--connect-to", f"{host}:443:127.0.0.1:{port}", "-o", str(root / "body"),
           "-D", str(root / "headers"), "-w", "%{http_code}"]
    if user:
        cmd += ["--user", "labadmin:" + user]
    actual = subprocess.check_output([*cmd, f"https://{host}{path}"], text=True)
    body = (root / "body").read_text()
    print(f"GET https://{host}{path}" + (" (labadmin)" if user else "") + f" -> HTTP {actual}")
    return int(actual), body, (root / "headers").read_text()


def check(root, port, host, path, status, marker=None, *, header=None, user=None, absent=None):
    actual, body, headers = get(root, port, host, path, user)
    if (actual != status or (marker and marker not in body) or (absent and absent in body)
            or (header and header.lower() not in headers.lower())):
        raise RuntimeError(f"Ответ на {host}{path} отличается от ожидаемого (HTTP {status})")


def check_pages(root, port, hidden_status):
    expected = {
        "docs/guide.txt": 200,
        "admin/": 401,
        "docs/.lab-check": hidden_status,
        "missing-page": 404,
    }
    words = root / "pages.txt"
    words.write_text("\n".join(expected) + "\n")
    output = root / "ffuf.json"
    cmd = ["ffuf", "-u", f"https://127.0.0.1:{port}/FUZZ",
           "-H", "Host: notes.test", "-sni", "notes.test",
           "-w", str(words), "-mc", "all", "-t", "1", "-rate", "2",
           "-timeout", "5", "-noninteractive", "-s", "-of", "json", "-o", str(output)]
    print("ffuf: 4 пути из учебного списка, 2 запроса в секунду")
    subprocess.run(["ffuf", "-V"], check=True)
    subprocess.run(cmd, check=True, capture_output=True)
    results = json.loads(output.read_text())["results"]
    actual = {row["input"]["FUZZ"]: row["status"] for row in results}
    for path, status in sorted(actual.items()):
        print(f"ffuf /{path}: HTTP {status}")
    if actual != expected:
        raise RuntimeError(f"Неожиданный результат ffuf: {actual}")


@contextmanager
def running_nginx(root, port):
    nginx = ["nginx", "-p", str(root), "-c", str(root / "nginx.conf"), "-e", "stderr"]
    subprocess.run([*nginx, "-t"], check=True)
    server = subprocess.Popen([*nginx, "-g", "daemon off;"])
    try:
        for _ in range(50):
            if server.poll() is not None:
                raise RuntimeError("nginx завершился при запуске")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.1)
        else:
            raise RuntimeError("nginx не начал принимать соединения")
        yield
    finally:
        server.terminate()
        server.wait()


def main():
    with tempfile.TemporaryDirectory(prefix="lab1-") as directory:
        root = Path(directory)
        root.chmod(0o755)
        (root / "tls").mkdir()
        password = secrets.token_hex(16)
        with socket.socket() as http, socket.socket() as https:
            http.bind(("127.0.0.1", 0))
            https.bind(("127.0.0.1", 0))
            port = https.getsockname()[1]
            prepare(root, http.getsockname()[1], port, password)

        subprocess.run(["nginx", "-v"], check=True)
        print(f"Стенд: 127.0.0.1:{port}, только учебные файлы")
        print("Прогон с исходной конфигурацией")
        with running_nginx(root, port):
            print("1. Проверка границы каталога alias")
            check(root, port, "notes.test", "/docs/guide.txt", 200, "LAB1_DOCS_FILE")
            check(root, port, "notes.test", "/docs../outside.txt", 404, absent="OUTSIDE_DOCS_MARKER")
            print("Контрольный файл за пределами docs недоступен.")

            print("2. Проверка выдачи скрытого файла")
            hidden_status, body, _ = get(root, port, "notes.test", "/docs/.lab-check")
            if hidden_status == 200 and "PRIVATE_TEST_MARKER" in body:
                print("Получена контрольная строка скрытого учебного файла.")
            elif hidden_status in (403, 404) and "PRIVATE_TEST_MARKER" not in body:
                print("Скрытый файл недоступен.")
            else:
                raise RuntimeError("Неожиданный ответ на скрытый файл")

            print("3. Проверка доступных страниц через ffuf")
            check_pages(root, port, hidden_status)
            check(root, port, "notes.test", "/admin/", 401, header="WWW-Authenticate: Basic", absent="LAB1_ADMIN")

        # Меняем только временный nginx.conf. Исходная обычная лаба не меняется.
        conf = root / "nginx.conf"
        text = conf.read_text().replace("location ^~ /docs/ {", "location /docs/ {")
        text = text.replace("location ^~ /admin/ {", "location /admin/ {")
        conf.write_text(text)
        print("Повторная проверка после исправления временной конфигурации")
        with running_nginx(root, port):
            check(root, port, "notes.test", "/docs/.lab-check", 404, absent="PRIVATE_TEST_MARKER")
            check(root, port, "notes.test", "/docs/guide.txt", 200, "LAB1_DOCS_FILE")
            check(root, port, "notes.test", "/admin/", 401, header="WWW-Authenticate: Basic", absent="LAB1_ADMIN")
            print("Контрольная строка больше не выдаётся. PASS")


if __name__ == "__main__":
    main()
