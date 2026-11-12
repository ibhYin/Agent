"""评测命令入口。

    python -m agent_engine.eval                 # 跑全套，落盘报告
    python -m agent_engine.eval --check         # 只体检题库，不跑模型
    python -m agent_engine.eval --limit 3       # 只跑前 3 题
    python -m agent_engine.eval --only t01,t07  # 只跑指定题
    python -m agent_engine.eval.compare A B     # 对比两份报告（见 compare.py）
"""
import argparse
import sys

from . import dataset, runner


def cmd_check() -> int:
    """体检题库。题目本身有问题时，跑出来的分数全是噪音。"""
    tasks = dataset.load()
    problems = dataset.validate(tasks)
    print(f"题库：{len(tasks)} 题")
    if problems:
        print(f"发现 {len(problems)} 个问题：")
        for p in problems:
            print("  -", p)
        return 1
    print("体检通过")
    return 0


def cmd_run(args) -> int:
    tasks = dataset.load()
    problems = dataset.validate(tasks)
    if problems:
        # 有坏题就不跑：分数会骗人
        print("题库体检未通过，先修题：", file=sys.stderr)
        for p in problems:
            print("  -", p, file=sys.stderr)
        return 1

    only = [s.strip() for s in args.only.split(",")] if args.only else None
    report = runner.run_all(tasks, limit=args.limit, only=only)
    path = runner.save_report(report)

    s = report["summary"]
    print()
    print("=" * 56)
    print(f"模型    {report['model']}")
    print(f"通过率  {s['accuracy']:.1%}  ({s['passed']}/{s['total']})")
    print(f"平均步数 {s['avg_steps']}    平均 token {s['avg_tokens']:.0f}")
    print(f"P50 {s['p50_seconds']}s    P95 {s['p95_seconds']}s")
    for d, m in s["by_difficulty"].items():
        print(f"  难度 {d}: {m['passed']}/{m['total']}  ({m['rate']:.0%})")
    for c, m in s["by_category"].items():
        print(f"  {c:14} {m['passed']}/{m['total']}  ({m['rate']:.0%})")
    print("=" * 56)
    print(f"报告：{path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)

    # `compare` 是子命令，与 askdb 的用法保持一致
    if argv and argv[0] == "compare":
        from .compare import main as compare_main
        return compare_main(argv[1:])

    parser = argparse.ArgumentParser(prog="python -m agent_engine.eval")
    parser.add_argument("--check", action="store_true", help="只体检题库")
    parser.add_argument("--limit", type=int, default=None, help="只跑前 N 题")
    parser.add_argument("--only", default=None, help="只跑指定题，逗号分隔")
    args = parser.parse_args(argv)

    if args.check:
        return cmd_check()
    return cmd_run(args)


if __name__ == "__main__":
    sys.exit(main())
