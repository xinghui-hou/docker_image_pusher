"""从仓库根目录运行 python3 -m scripts.preview_cleanup REGISTRY/NAMESPACE，只读。"""

import argparse
from collections import defaultdict
from pathlib import Path
import subprocess

from scripts.sync_images import crane, parse_images
from scripts.update_images import BEGIN_PREFIX, END_PREFIX, load_config, parse_ver, qualified_source


def managed_tags(lines):
    """只认历史托管块中与源仓库相符的版本行，不采集手工标签。"""
    tags = defaultdict(set)
    owner = None
    for line in lines:
        line = line.strip()
        if line.startswith(BEGIN_PREFIX):
            owner = line[len(BEGIN_PREFIX):].split()[0]
        elif line.startswith(END_PREFIX):
            owner = None
        elif owner and line and not line.startswith("#") and "--tag=" not in line:
            src, _, tag = line.split()[-1].rpartition(":")
            if qualified_source(src) == owner and parse_ver(tag):
                tags[src].add(tag)
    return tags


def history():
    def git(*args):
        return subprocess.check_output(["git", *args], text=True).splitlines()

    tags = defaultdict(set)
    for rev in git("log", "--format=%H", "--", "images.txt"):
        for src, names in managed_tags(git("show", rev + ":images.txt")).items():
            tags[src].update(names)
    return tags


def candidates(digests, active, protected, historical, variants, keep):
    """按版本号比较。清单不完整、版本相同或与保留项共用摘要时不建议清理。"""
    if not active or not (protected | active) <= digests.keys():
        return set()
    versions = {}
    for tag in digests.keys() & (historical | active):
        ver = parse_ver(tag)
        if ver and ver[4] in variants:
            versions[tag] = ver[:4]
    if not active <= versions.keys():
        return set()
    lowest = min(versions[tag] for tag in active)
    newest = set(sorted(set(versions.values()), reverse=True)[:keep])
    old = {tag for tag, ver in versions.items() if ver < lowest and ver not in newest}
    old -= protected | {"latest"}
    reserved = {digests[tag] for tag in digests.keys() - old}
    return {tag for tag in old if digests[tag] not in reserved}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", help="目标仓库域名/命名空间")
    parser.add_argument("--keep-versions", type=int, help="至少保留的托管稳定版数量，默认沿用 max_versions")
    args = parser.parse_args()
    if args.keep_versions is not None and args.keep_versions < 1:
        parser.error("--keep-versions 必须为正数")
    cfg = load_config("config/tracked-images.yaml")
    lines = Path("images.txt").read_text(encoding="utf-8").splitlines()
    active, historical = managed_tags(lines), history()
    images = parse_images(lines)
    print("只读预览，按版本号筛选。请在控制台操作前确认部署及回滚依赖。")
    for item in cfg["images"]:
        src = item["source"]
        targets = {img.target.split(":")[0] for img in images if img.source.startswith(src + ":")}
        if len(targets) != 1 or not active[src]:
            print(f"[跳过] {src} 无托管版本或目标不唯一")
            continue
        repo = targets.pop()
        protected = {img.target.split(":")[1] for img in images if img.target.startswith(repo + ":")}
        base = args.destination.rstrip("/") + "/" + repo
        tags = set(crane("ls", base).splitlines())
        missing = (protected | active[src]) - tags
        if missing:
            print(f"[跳过] {repo} 清单尚未同步完整，缺少 {sorted(missing)}")
            continue
        keep = args.keep_versions or item.get("max_versions", cfg.get("max_versions", 3))
        digests = {tag: crane("digest", f"{base}:{tag}") for tag in sorted(tags)}
        old = candidates(digests, active[src], protected, historical[src],
                         item.get("preferred_variants") or [""], keep or len(tags))
        print(f"[待核对] {repo} 共 {len(old)} 个", *sorted(old))
        print(f"[保留] {repo}", *sorted(tags - old))


if __name__ == "__main__":
    main()
