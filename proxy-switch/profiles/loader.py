#!/usr/bin/env python3
"""Profile 加载器 - 从 JSON 文件加载部署配置"""

import json
import os
import sys

PROFILES_DIR = os.path.join(os.path.dirname(__file__))


def load_profile(name: str) -> dict:
    """加载 profile 配置"""
    profile_path = os.path.join(PROFILES_DIR, f"{name}.json")
    if not os.path.exists(profile_path):
        print(f"Error: Profile '{name}' not found at {profile_path}", file=sys.stderr)
        print(f"Available profiles: {list_available_profiles()}", file=sys.stderr)
        sys.exit(1)

    with open(profile_path) as f:
        config = json.load(f)

    if config.get("disabled"):
        print(f"Error: Profile '{name}' is disabled (retired): {config.get('_note', '')}", file=sys.stderr)
        print(f"Available profiles: {list_available_profiles()}", file=sys.stderr)
        sys.exit(1)

    config["_profile_name"] = name
    config["_profile_path"] = profile_path
    return config


def list_available_profiles() -> list[str]:
    """列出所有可用 profile（跳过 disabled / retired 的条目）"""
    profiles = []
    for f in os.listdir(PROFILES_DIR):
        if not f.endswith(".json"):
            continue
        path = os.path.join(PROFILES_DIR, f)
        try:
            with open(path) as fh:
                if json.load(fh).get("disabled"):
                    continue
        except (OSError, json.JSONDecodeError):
            continue
        profiles.append(f[:-5])  # Strip .json
    return sorted(profiles)


def print_profile_summary(profile: str) -> None:
    """打印 profile 概要"""
    config = load_profile(profile)
    print(f"Profile: {profile}")
    print(f"  Engine:   {config.get('engine', '?')}")
    print(f"  Port:     {config.get('port', '?')}")
    print(f"  Model:    {config.get('model', '?')}")
    if config.get("proxy_port"):
        print(f"  Proxy:    {config.get('proxy_type', '?')} on port {config['proxy_port']}")
    if config.get("proxy_tool"):
        print(f"  ProxyCLI: {config['proxy_tool']}")
    print()


if __name__ == "__main__":
    if len(sys.argv) > 1:
        print_profile_summary(sys.argv[1])
    else:
        print("Available profiles:")
        for p in list_available_profiles():
            print(f"  {p}")
