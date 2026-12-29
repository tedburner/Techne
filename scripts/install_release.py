#!/usr/bin/env python3
"""Bootstrap an explicitly versioned and checksum-pinned Techne release."""
import argparse
import hashlib
import json
from pathlib import Path, PureWindowsPath
import re
import subprocess
import sys
import tempfile
import urllib.request
import zipfile

MAX_BYTES = 64 * 1024 * 1024


class ReleaseArguments(argparse.ArgumentParser):
    """Keep the standalone bootstrap usable before the installer is downloaded."""
    def error(self, message):
        if "--json" in sys.argv:
            print(json.dumps({"error": message}, ensure_ascii=False))
            self.exit(2)
        super().error(message)


def unpack(stream, folder, version, checksum):
    archive = folder / "techne.zip"
    sha = hashlib.sha256()
    with archive.open("xb") as out:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            if out.tell() + len(chunk) > MAX_BYTES:
                raise ValueError("下载超过 64 MiB")
            sha.update(chunk)
            out.write(chunk)
    if sha.hexdigest() != checksum.lower():
        raise ValueError("ZIP 的 SHA-256 与指定值不符")
    target = folder / "bundle"
    with zipfile.ZipFile(archive) as z:
        if sum(i.file_size for i in z.infolist()) > MAX_BYTES:
            raise ValueError("解压大小超过 64 MiB")
        seen = set()
        for member in z.infolist():
            name = member.filename
            path = PureWindowsPath(name)
            if (path.anchor or ".." in path.parts or ":" in name or "\\" in name
                    or name.casefold() in seen or path.is_reserved()):
                raise ValueError("压缩包路径不合法")
            seen.add(name.casefold())
        if z.read("VERSION").decode().strip() != version:
            raise ValueError("压缩包版本与指定版本不符")
        z.extractall(target)
    entry = target / "scripts/installer.py"
    if not entry.is_file():
        raise ValueError("压缩包缺少安装器")
    return entry


def main():
    parser = ReleaseArguments(description=__doc__, allow_abbrev=False)
    parser.add_argument("--version", required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--archive", help="本地发布 ZIP 或 HTTPS 下载地址，默认使用 GitHub Releases")
    args, flags = parser.parse_known_args()
    if not re.fullmatch(r"\d+\.\d+\.\d+(?:-[a-zA-Z0-9.-]+)?", args.version):
        parser.error("需要固定版本号")
    if not re.fullmatch(r"[A-Fa-f0-9]{64}", args.sha256):
        parser.error("需要 64 位十六进制 SHA-256")
    source = args.archive or ("https://github.com/tedburner/Techne/releases/download/"
                              f"v{args.version}/my-skills-{args.version}.zip")
    try:
        with tempfile.TemporaryDirectory(prefix="techne-") as tmp:
            if source.startswith("https://"):
                stream = urllib.request.urlopen(source, timeout=30)
            else:
                stream = Path(source).open("rb")
            with stream:
                if hasattr(stream, "geturl") and not stream.geturl().startswith("https://"):
                    raise ValueError("仅接受 HTTPS 下载")
                entry = unpack(stream, Path(tmp), args.version, args.sha256)
            return subprocess.call([sys.executable, "-X", "utf8", "-B", str(entry), *flags])
    except (KeyError, ValueError, OSError, zipfile.BadZipFile) as exc:
        if "--json" in flags:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        else:
            print(f"安装失败 {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
