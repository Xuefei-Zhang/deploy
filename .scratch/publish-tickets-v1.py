#!/usr/bin/env python3
"""把 spec #41 切成 tracer-bullet tickets 并发布到 GitHub Issues.

设计取舍：
  * 一个脚本统一发布 —— 9 个 issue + 9 条 sub-issue 关系 + 8 条依赖边，
    手工敲 30 次 gh 命令必然出错。
  * **先试原生依赖边**：先创建 01/02，把 02 的 blocked_by 指向 01；
    若写成功就用原生关系（正文里省掉 "Blocked by" 段落），
    写失败则回填文本段落，不影响 ticket 内容与顺序。
  * 不动父 issue #41。

用法：
    python3 .scratch/publish-tickets-v1.py --dry
    python3 .scratch/publish-tickets-v1.py
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile

PARENT = 41
LABEL = "ready-for-agent"
HERE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(HERE, "tickets-v1")


def gh(*args: str) -> str:
    r = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args[:3])}… failed: {r.stderr.strip()[:400]}")
    return r.stdout.strip()


def repo() -> str:
    return gh("repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner")


# ─────────────────────────── 9 个 ticket ───────────────────────────
# 顺序 = 依赖顺序（blockers first）。blockers 用 slug 表达，发布时换成真 issue 号。

TICKETS: list[dict] = [
    {
        "slug": "01-land-v0",
        "title": "feat(bench): 落地 V0 — 环境门、记录层、冻结 fixture 与 quick 档",
        "blockers": [],
        "body": """## Parent

#41 — 性能/正确性测试框架 V1

## What to build

让 V0 这套东西成为仓库的一部分，并成为回答「这次改动有没有把东西弄坏」的唯一默认方式：
一条 `deploy test quick`，要么产出带身份指纹的速度数字，要么明确拒绝出数。

这是 V1 的前置落地步骤（prefactor），本身不是垂直切片 —— 其余 ticket 全部坐在它上面。

## Acceptance criteria

- [ ] 环境门、记录层、fixture 层、档位编排四个模块，三份 ADR（REFUSE-TO-MEASURE /
      双吞吐口径与双门 / 记录不可变），术语表，以及新增的单元测试全部进入版本库，
      工作区干净
- [ ] CI 的 validate 作业在 self-hosted runner 上通过：编译清单含四个新模块，
      单测清单含三个新测试文件
- [ ] CI 的 prod-chain 作业里有一条**非阻断**的环境观测步骤（环境脏不是代码缺陷，红叉不能贬值）
- [ ] `deploy test quick` 在环境脏时以退出码 3 结束，且落盘的记录里**没有任何速度数字**，
      原因（外来 GPU 进程 / 活跃 swap / 未预热）写进记录
- [ ] `deploy test quick` 在环境干净时以退出码 0 结束，且每个性能格**同时**给出
      单请求与聚合两个口径（含并发数）
- [ ] 正确性格在环境脏时仍然照跑照记（接口不出数据本身就是故障）
- [ ] 生成物漂移门禁 `--check` 退出码 0
""",
    },
    {
        "slug": "02-unregistered-change",
        "title": "feat(bench): 未登记变更检测 — 指纹变了但没有重启事件时判对比无效",
        "blockers": ["01-land-v0"],
        "body": """## Parent

#41 — 性能/正确性测试框架 V1

## What to build

当引擎的配置指纹在两次运行之间发生变化、而记录流里**没有**对应的重启事件时，
这次对比必须被判为无效，并在 CLI 输出里说清原因与涉及的指纹 —— 而不是悄悄给一个 NEUTRAL。

这治的是真实事故形态：某天 9070 被重复启动多次，配置在投机解码的两种取值之间反复横跳，
而所有 A/B 结论都建立在"这几次跑的是同一套参数"这个错误假设上。

## Acceptance criteria

- [ ] 能识别「配置指纹变了 + 记录流里没有重启事件」= 未登记变更，并据此判定本次对比无效
- [ ] 该情形下 CLI 输出的 JSON 里含无效原因与两个指纹值，管道消费方能直接读出
- [ ] 变更**已登记**（同一变更对应一条重启事件）时不误报
- [ ] 两次运行指纹一致时行为不变（该 NEUTRAL 还是 NEUTRAL，该 GAIN 还是 GAIN）
- [ ] 上述三种情形各有离线单测覆盖
- [ ] 脏环境下的实测：跑出 REFUSED 即为合格结果（它证明门在工作），并留痕
""",
    },
    {
        "slug": "03-sweep-execution",
        "title": "feat(bench): sweep 执行路径 — 生命周期适配器、逐变体重启、每个变体后恢复",
        "blockers": ["01-land-v0"],
        "body": """## Parent

#41 — 性能/正确性测试框架 V1

## What to build

让 `deploy test sweep` 第一次能真正换配置测：按变体顺序，逐个把 9070 重启到目标配置、
跑同一套 quick 格子、落盘记录、**在该变体结束后立即恢复原配置**；
任一变体失败即中止并恢复。不带显式授权时，它仍然只打印计划、完全不碰 9070。

「把 9070 重启成某个配置」必须收敛成一个可注入的适配器 —— 这是整个仓库里唯一会碰生产模型
生命周期的地方，也是唯一能让编排逻辑在不重启生产模型的前提下被测试的办法。

## Acceptance criteria

- [ ] 生命周期适配器成为可注入接口（重启到目标配置 / 查当前配置 / 健康检查），
      生产实现复用现有 profile 启停路径
- [ ] 计划模式（默认）：只输出变体清单与将要发生的动作，**不调用任何生命周期操作**
- [ ] 执行模式（需显式授权）：逐变体重启 → 跑 quick 格子 → 记录 → 恢复；每个变体都带
      `variant` 字段说明改动的是哪个 knob 及其取值
- [ ] 任一变体失败即中止，**且恢复一定执行**（用假适配器断言恢复被调用）
- [ ] 非交互环境下不自动执行
- [ ] 变体描述的是「哪个 YAML 字段改成什么值」，不得直接编辑生成物；执行前通过生成物漂移门禁的校验路径
- [ ] 脏环境下的实测：跑出 REFUSED 即为合格结果，并留痕
""",
    },
    {
        "slug": "04-full-tier",
        "title": "feat(bench): full 档真实跑通 — 含过 15721 的 agent 路径格",
        "blockers": ["01-land-v0"],
        "body": """## Parent

#41 — 性能/正确性测试框架 V1

## What to build

让 full 档第一次端到端跑完并产出记录：2K / 32K / 128K / 170K 四档上下文 × 1/4 并发、
并发扫描、以及**过 15721 的 Anthropic Messages 路径**上的正确性格。

直连 9070 正常**不能**证明 agent 路径正常 —— Claude Code 与 OpenCode 走的是 15721 的
`/v1/messages`，而历史上出问题（不出数据、thinking 不弹）的正是这条。

## Acceptance criteria

- [ ] full 档的全部格子都能跑完并落盘一条 run record，每个性能格同时给单请求与聚合两个口径
- [ ] agent 路径格能抓到「连接成功但一个 token 都不回」的形态，并判为失败而非通过
- [ ] 冷态与热态首 token 时间分开记录；首 token 门只对热态生效
- [ ] 重复格的噪声地板被计算并写入记录
- [ ] 单次请求超过硬超时 = 硬失败；累计两次硬失败中止整轮
- [ ] 离线/假适配器验证全部通过（新增行为均有单测）
- [ ] 干净环境实测：产出**第一份带身份指纹的真实 run record**，并把其中的单请求吞吐
      与 23.15 tok/s 的需求线并列呈现（不注释"够不够"，只给事实）
- [ ] 脏环境实测：跑出 REFUSED 即为合格结果，并留痕
""",
    },
    {
        "slug": "06a-quality-runner",
        "title": "feat(bench): 质量臂① — 跑分适配器与分数裁决",
        "blockers": ["01-land-v0"],
        "body": """## Parent

#41 — 性能/正确性测试框架 V1

## What to build

把「跑一次评测并取回逐样本结果」收敛成一个可注入的适配器，并把「分数 → 裁决」留在本仓库：
质量格有自己的 `score`，与性能格共享同一条记录流、同一套基线指纹规则。

本 ticket 只交付**离线可验证**的那一半（适配器形状 + 裁决逻辑 + 记录结构），
真实跑分与数据集落地在 06b。

## Acceptance criteria

- [ ] 跑分适配器是可注入接口，返回逐样本结果与总分；裁决逻辑不在适配器内
- [ ] 质量格与性能格共用同一记录外壳（格名 / 类型 / 结论 / 重复次数 / 原始样本），
      质量格以 `score` 替代吞吐字段
- [ ] 分数与基线相比时沿用同一套规则：指纹不一致即 STALE-BASELINE，噪声带内为 NEUTRAL
- [ ] 质量格在温度 0 下运行的设定被写进记录；同时记录 reasoning token 数
- [ ] 数据集清单缺失时**拒绝运行**，而不是跑一个来路不明的数据集
- [ ] 用罐头结果覆盖上述每条判据，全部离线可跑
- [ ] 质量臂不联网：运行时禁止下载任何数据
""",
    },
    {
        "slug": "07-profile-arm",
        "title": "feat(bench): profile 臂 — 采谱配方与权限前置检查",
        "blockers": ["01-land-v0"],
        "body": """## Parent

#41 — 性能/正确性测试框架 V1

## What to build

把「每步约 26ms 的引擎 CPU 热点」从口头调查变成可重复的采谱配方：框架先检查采谱权限，
权限具备就给出可直接执行的采谱与聚合配方；权限不具备就**明确报「不可用」并说明缺什么**，
而不是静默跳过。

本 ticket 不追根因，只保证下一次调查不必从零开始。

## Acceptance criteria

- [ ] 框架输出的采谱配方是可直接执行的（含引擎进程定位、采样时长、输出格式与聚合方式）
- [ ] 采谱前先做权限前置检查（ptrace 作用域 / 能力），并区分"权限不足"与"采样器未安装"两种情况
- [ ] 权限不足时明确报不可用，并把原因写进记录；不得静默跳过该臂
- [ ] 配方本身与运行时状态无关（同一配方在任何一次运行中可复现）
- [ ] 离线单测覆盖：权限具备 / 权限不足 / 采样器缺失三条分支
""",
    },
    {
        "slug": "06b-quality-datasets",
        "title": "feat(bench): 质量臂② — 数据集一次性落地与首次真实跑分",
        "blockers": ["06a-quality-runner"],
        "body": """## Parent

#41 — 性能/正确性测试框架 V1

## What to build

让质量臂第一次真的跑出分数：对本地 9070 跑一组 Tier A 公认基准，分数进记录流。
数据集**一次性**落地并附哈希清单，此后永久离线、可校验、不随上游版本漂移。

Tier A 科目：GPQA Diamond、IFBench、LiveCodeBench v6 子集、AIME25、MMLU-Pro 子集。
选择依据是这些正是 Qwen3.8-27B 官方模型卡与社区实践用来比较的项目，且不需要沙箱。

## Acceptance criteria

- [ ] 五个科目都能对本地 9070 跑完并给出分数，逐样本结果落盘
- [ ] 分数与 reasoning token 数进同一份 run record，与性能格并列
- [ ] 数据集一次性落地到本机，附每个数据集的 SHA256 清单并进入版本库；运行时强制离线
- [ ] 清单与磁盘内容不一致时拒绝运行并报出差集
- [ ] 每个科目的样本数与判分方式写进记录（避免"分数"成为不可追溯的数字）
- [ ] 离线验证：用罐头结果与真清单跑通整条路径
- [ ] 真实跑分：至少完成一次完整跑分并把结果留痕（这构成质量基线）
""",
    },
    {
        "slug": "05-b-arm-opencode",
        "title": "feat(bench): B 档 — OpenCode 进程级回放与验收判据",
        "blockers": ["04-full-tier"],
        "body": """## Parent

#41 — 性能/正确性测试框架 V1

## What to build

把 B 档从「过 15721 发一个 170K 检索任务」升级为**真实 agent 进程级回放**：
拉起 OpenCode 子进程，在冻结的 A 档 fixture 上执行一个固定任务，并有明确的验收判据。
挂起、答错、不出数据三种结局都进记录。

依赖 04 的理由：B 档要走的就是 agent 路径，先让 full 档把那条路的管道验证过更省事。

## Acceptance criteria

- [ ] 能拉起真实 OpenCode 子进程执行固定任务，并把它的原始输出留痕
- [ ] 验收判据是一句话能说清的（任务改对了 / 检索到了），且判据在记录里可见
- [ ] 与 A 档共用同一个 170K 冻结 fixture，不维护第二套语料
- [ ] 子进程挂起有硬超时，超时判硬失败而非成功
- [ ] 无默认配置污染：不得改动用户在用的 agent 配置，环境变量与工作目录显式隔离
- [ ] 离线验证：用假命令验证编排、超时与三种结局的记录形态
- [ ] 真实回放：至少完成一次完整回放并留痕（脏环境下 REFUSED 也算合格结果）
""",
    },
    {
        "slug": "08-first-ab-mtp",
        "title": "feat(bench): 第一个真实 A/B — num_speculative_tokens 1 vs 3",
        "blockers": ["03-sweep-execution", "04-full-tier"],
        "body": """## Parent

#41 — 性能/正确性测试框架 V1

## What to build

用刚建好的框架回答用户最初的那个问题：投机解码每步草稿几个 token。
在干净环境下，用 sweep 把同一模型的该取值在 1 与 3 之间切换，同工况、多次重复，
把结论以 GAIN / NEUTRAL / REGRESSION / STALE-BASELINE 的形式落进记录，
并据此决定生产配置的取值（附一份 ADR）。

背景冲突：同卡的社区实践给出 100–115 tok/s（草稿 3 个），而本地 HF 讨论区给出
逐位接受率在深度 2 上仅 0.60 / 0.35，结论是再深就亏。两者用的是不同模型的数字，
只能用自己的 A/B 收口。**注意投机解码是验证式的，原理上不损失精度，因此本 ticket 不依赖质量臂。**

## Acceptance criteria

- [ ] 两个变体各跑够重复次数（每格 ≥3 次），取中位并记录噪声地板
- [ ] 判定使用双门：与基线比（噪声门）+ 与需求线比（绝对门），两个吞吐口径都给
- [ ] 基线身份完整（checkpoint、配置指纹、引擎启动时刻），指纹不一致即 STALE-BASELINE
- [ ] 同时记录验收率与每步耗时，用它复核"更深的草稿到底赚不赚"的成本模型
- [ ] 结论落进记录流，并据此更新生产配置的取值或维持现状
- [ ] 决策写进一份 ADR（含被否决的取值与原因）
- [ ] 全程遵守三阶段生命周期；任何时刻失败都恢复到原配置并验活
- [ ] 脏环境下不出结论：判 REFUSED 并把原因留痕，改约干净窗口
""",
    },
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry", action="store_true")
    args = ap.parse_args()
    r = repo()
    print(f"repo: {r} | parent: #{PARENT} | label: {LABEL} | tickets: {len(TICKETS)}")
    os.makedirs(OUT_DIR, exist_ok=True)
    for i, t in enumerate(TICKETS, 1):
        p = os.path.join(OUT_DIR, f"{t['slug']}.md")
        with open(p, "w", encoding="utf-8") as f:
            f.write(t["body"])
        print(f"  [{i}/{len(TICKETS)}] {t['slug']:24} blocked_by={t['blockers']} body={len(t['body'])}B")
    if args.dry:
        print("\n--dry: 未创建任何 issue。")
        return 0

    created: dict[str, dict] = {}
    print("\n=== 创建 issue（依赖顺序）===")
    for t in TICKETS:
        tmp = tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8")
        tmp.write(t["body"])
        tmp.close()
        url = gh("issue", "create", "--repo", r, "--title", t["title"],
                 "--body-file", tmp.name, "--label", LABEL)
        os.unlink(tmp.name)
        num = int(url.rstrip("/").rsplit("/", 1)[-1])
        iid = int(gh("api", f"repos/{r}/issues/{num}", "--jq", ".id"))
        created[t["slug"]] = {"num": num, "id": iid, "url": url}
        print(f"  #{num}  {t['slug']:24} id={iid}  {url}")

    print("\n=== 挂成父 issue 的 sub-issue ===")
    native_ok = True
    for slug, c in created.items():
        try:
            gh("api", "-X", "POST", f"repos/{r}/issues/{PARENT}/sub_issues",
               "-F", f"sub_issue_id={c['id']}")
            print(f"  #{c['num']} → #{PARENT} ok")
        except RuntimeError as e:
            native_ok = False
            print(f"  #{c['num']} → #{PARENT} FAILED: {e}")

    print("\n=== 原生 blocked_by 依赖边 ===")
    edges_ok = True
    for t in TICKETS:
        for b in t["blockers"]:
            try:
                gh("api", "-X", "POST",
                   f"repos/{r}/issues/{created[t['slug']]['num']}/dependencies/blocked_by",
                   "-F", f"issue_id={created[b]['id']}")
                print(f"  #{created[t['slug']]['num']} blocked_by #{created[b]['num']} ok")
            except RuntimeError as e:
                edges_ok = False
                print(f"  #{created[t['slug']]['num']} blocked_by #{created[b]['num']} "
                      f"FAILED: {e}")

    # 原生边不可用时回填文本段落，保证依赖信息不丢
    if not edges_ok:
        print("\n原生依赖边不可用 → 回填 'Blocked by' 文本段落")
        for t in TICKETS:
            if not t["blockers"]:
                continue
            body = t["body"].rstrip() + "\n\n## Blocked by\n\n" + "\n".join(
                f"- #{created[b]['num']} {b}" for b in t["blockers"]) + "\n"
            tmp = tempfile.NamedTemporaryFile("w", suffix=".md", delete=False, encoding="utf-8")
            tmp.write(body)
            tmp.close()
            gh("issue", "edit", str(created[t["slug"]]["num"]), "--repo", r,
               "--body-file", tmp.name)
            os.unlink(tmp.name)
            print(f"  #{created[t['slug']]['num']} 已回填文本依赖")

    index = os.path.join(OUT_DIR, "INDEX.md")
    with open(index, "w", encoding="utf-8") as f:
        f.write(f"# tickets-v1 索引（parent #{PARENT}）\n\n")
        f.write(f"sub-issue 原生边: {'ok' if native_ok else 'FAILED'}\n")
        f.write(f"blocked_by 原生边: {'ok' if edges_ok else 'FAILED（已回填文本）'}\n\n")
        for t in TICKETS:
            c = created[t["slug"]]
            f.write(f"- [#{c['num']}]({c['url']}) {t['slug']} — blocked_by: "
                    f"{', '.join('#' + str(created[b]['num']) for b in t['blockers']) or 'none'}\n")
    print(f"\n索引 → {index}")
    print(json.dumps({k: v["num"] for k, v in created.items()}, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
