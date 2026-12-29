#!/usr/bin/env python3
"""按平台复制 images.txt 中的镜像。仅依赖 Python 标准库和 crane。"""

import argparse
from collections import defaultdict
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time


@dataclass(frozen=True)
class Image:
    source: str
    platform: str
    target: str
    managed_latest: bool


def parse_images(lines):
    entries = []
    owners = defaultdict(set)
    managed = False
    for number, line in enumerate(lines, 1):
        line = line.strip()
        if line.startswith("# >>> BEGIN managed:"):
            managed = True
        if line.startswith("# <<< END managed:"):
            managed = False
        if not line or line.startswith("#"):
            continue
        match = re.fullmatch(r"(?:--platform[=\s](\S+)\s+)?(--tag=latest\s+)?([^-\s]\S*)", line)
        if not match:
            raise ValueError(f"images.txt 第 {number} 行格式错误")
        platform, alias, src = match.groups()
        if alias and not managed:
            raise ValueError("--tag=latest 只用于托管块内的版本别名")
        path = src.split("@", 1)[0]
        owner, _, leaf = path.rpartition("/")
        name, _, tag = leaf.partition(":")
        owners[name].add(owner)
        entries.append((src, platform, owner, name, "latest" if alias else tag or "latest", managed))

    images = []
    seen = {}
    for src, platform, owner, name, tag, managed in entries:
        prefix = platform.replace("/", "_") + "_" if platform and "," not in platform else ""
        if len(owners[name]) > 1 and owner:
            prefix += owner.split("/")[-1] + "_"
        target = f"{prefix}{name}:{tag}"
        if target in seen and seen[target] != src:
            raise ValueError(f"{seen[target]} 和 {src} 的目标 tag 冲突：{target}")
        seen[target] = src
        platform = platform or "linux/amd64"
        if "/" not in platform:
            platform = "linux/" + platform
        images.append(Image(src, platform, target, managed and tag == "latest"))
    if not images:
        raise ValueError("没有可同步的镜像")
    # 先验证版本号，再更新托管的 latest，避免发布无法追溯的浮动标签。
    return sorted(images, key=lambda img: img.managed_latest)


def copy_image(command):
    """监测复制子进程的写入量。大层仍在传输时，不能只按静默时间判断超时。"""
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True) as proc:
        stats = Path(f"/proc/{proc.pid}/io")
        previous = idle = layers = 0
        while True:
            try:
                out, err = proc.communicate(timeout=60)
                return subprocess.CompletedProcess(command, proc.returncode, out, err)
            except subprocess.TimeoutExpired as exc:
                # communicate 超时时 stderr 是截至当前的累计字节串。
                completed = (exc.stderr or b"").count(b"blob: sha256:")
                try:
                    written = int(dict(line.split(": ") for line in stats.read_text().splitlines())["wchar"])
                except (OSError, KeyError, ValueError):
                    written = None
                progress = completed > layers
                if written is not None:
                    progress |= written - previous >= 1024 * 1024
                    previous = written
                idle = 0 if progress else idle + 1
                layers = completed
                amount = f"，进程累计写入约 {written // 1048576} MiB" if written is not None else ""
                print(f"  已处理 {layers} 层{amount}，连续 {idle} 分钟无明显进展")
                if idle >= (4 if written is not None else 20):
                    proc.kill()
                    _, err = proc.communicate()
                    return subprocess.CompletedProcess(command, 1, "", err + f"\ntimeout: {idle} 分钟无进展")


def run_crane(args):
    command = ["crane", *args]
    if args[0] == "copy":
        return copy_image(command)
    try:
        return subprocess.run(command, capture_output=True, text=True, timeout=90)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(command, 1, "", "timeout: 查询摘要超过 90 秒")


def crane(*args, missing_ok=False):
    for attempt in range(3):
        result = run_crane(args)
        if result.returncode == 0:
            return result.stdout.strip()
        # 不在公开日志中输出 blob 请求的临时签名参数。
        error = re.sub(r"\?[^\s\"]+", "?...", result.stderr.strip())
        if missing_ok and re.search(r"MANIFEST_UNKNOWN|NAME_UNKNOWN|404 Not Found", error):
            return None
        if attempt == 2 or not re.search(
            r"429|TOOMANYREQUESTS|\b5\d\d\b|timeout|timed out|EOF|connection reset",
            error, re.I
        ):
            raise RuntimeError(error[-800:])
        delay = (15, 60)[attempt]
        print(f"  {args[0]} 临时错误，{delay}s 后重试：{error[-300:]}")
        time.sleep(delay)


def index_digest(ref, platforms):
    """按索引摘要复制全部平台，禁止上游单架构 tag 被误当作双架构。"""
    digest = crane("digest", ref)
    path = ref.split("@", 1)[0]
    if ":" in path.rsplit("/", 1)[-1]:
        path = path.rsplit(":", 1)[0]
    try:
        index = json.loads(crane("manifest", f"{path}@{digest}"))
        available = {f"{p['os']}/{p['architecture']}"
                     for p in (m.get("platform") or {} for m in index["manifests"])
                     if p.get("os") and p.get("architecture")}
    except (ValueError, KeyError, TypeError) as exc:
        raise RuntimeError(f"{ref} 没有可用的多架构索引") from exc
    missing = set(platforms.split(",")) - available
    if missing:
        raise RuntimeError(f"{ref} 缺少架构 {sorted(missing)}")
    return digest


def sync(images, destination=None):
    verified = {}
    summary = ["## 镜像同步" if destination else "## 上游检查（只读）", ""]
    failed = False
    for image in images:
        phase = "查询上游"
        print(f"[{phase}] {image.source} ({image.platform})")
        try:
            multi = "," in image.platform
            digest = (index_digest(image.source, image.platform) if multi
                      else crane("digest", "--platform", image.platform, image.source))
            repo, tag = image.target.rsplit(":", 1)
            key = (repo, image.platform, digest)
            alias = ""
            if image.managed_latest:
                phase = "匹配版本"
                if key not in verified:
                    raise RuntimeError("没有成功核对的同摘要版本，保留目标 latest")
                alias = f" = {verified[key]}"
            status = "只读"
            if destination:
                dst = f"{destination}/{image.target}"
                phase = "查询目标"
                if crane("digest", dst, missing_ok=True) == digest:
                    status = "跳过"
                else:
                    phase = "复制"
                    if image.managed_latest:
                        # 层和版本 manifest 已在同一 ACR 仓库，只重指向别名。
                        phase = "更新别名"
                        print(f"[{phase}] {image.target}{alias} {digest}")
                        crane("tag", f"{destination}/{repo}:{verified[key]}", tag)
                    else:
                        # 固定已解析的上游平台摘要，避免查询后上游 tag 漂移。
                        source = image.source.split("@", 1)[0]
                        if ":" in source.split("/")[-1]:
                            source = source.rsplit(":", 1)[0]
                        print(f"[{phase}] {image.target} {digest}")
                        crane("copy", "--jobs", "2", f"{source}@{digest}", dst)
                    phase = "回读目标"
                    if crane("digest", dst) != digest:
                        raise RuntimeError("目标摘要与源摘要不一致")
                    status = "已验证"
                if multi:
                    phase = "验证多架构索引"
                    if index_digest(dst, image.platform) != digest:
                        raise RuntimeError("目标架构索引不匹配")
            verified.setdefault(key, tag)
            message = f"[{status}] {image.target}{alias} ({image.platform}) {digest}"
        except RuntimeError as exc:
            failed = True
            message = f"[失败/{phase}] {image.source}"
            print(f"::error::{message}")
            print(str(exc), file=sys.stderr)
        if not message.startswith("[失败"):
            print(("::notice::" if os.getenv("GITHUB_ACTIONS") else "") + message)
        summary.append(f"- `{message}`")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
            fh.write("\n".join(summary) + "\n")
    return int(failed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--images", type=Path, default=Path("images.txt"))
    parser.add_argument("--dry-run", action="store_true", help="只核对源端摘要和版本映射")
    args = parser.parse_args()
    destination = None
    if not args.dry_run:
        registry = os.getenv("ALIYUN_REGISTRY", "").strip("/")
        namespace = os.getenv("ALIYUN_NAME_SPACE", "").strip("/")
        if not registry or not namespace:
            parser.error("请设置 ALIYUN_REGISTRY 和 ALIYUN_NAME_SPACE")
        destination = f"{registry}/{namespace}"
    return sync(parse_images(args.images.read_text(encoding="utf-8").splitlines()), destination)


if __name__ == "__main__":
    sys.exit(main())
