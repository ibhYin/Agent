"""对比两份评测报告，看清楚"改了配置之后，哪些题变了"。

只报差异，不重新判定：两份报告的结论都是各自跑出来的，
这里只做集合运算。总分变了多少、哪几题从错变对、哪几题从对变错，
这才是判断"这次改动有没有用"的依据。
"""
import argparse
import json
import sys
from pathlib import Path


def load_report(path: str | Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _by_id(report: dict) -> dict[str, dict]:
    return {r["id"]: r for r in report.get("results", [])}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="compare", description="对比两份评测报告")
    parser.add_argument("a", help="基线报告路径")
    parser.add_argument("b", help="新报告路径")
    args = parser.parse_args(argv)

    a, b = load_report(args.a), load_report(args.b)
    sa, sb = a["summary"], b["summary"]

    print(f"基线：{a['generated_at']}  {a.get('model', '?')}")
    print(f"新版：{b['generated_at']}  {b.get('model', '?')}")
    print()
    print(f"通过率  {sa['accuracy']:.1%} -> {sb['accuracy']:.1%}  "
          f"({sa['passed']}/{sa['total']} -> {sb['passed']}/{sb['total']})")
    print(f"平均步数 {sa['avg_steps']} -> {sb['avg_steps']}")
    print(f"平均token {sa['avg_tokens']:.0f} -> {sb['avg_tokens']:.0f}")
    print(f"P95      {sa['p95_seconds']}s -> {sb['p95_seconds']}s")

    ra, rb = _by_id(a), _by_id(b)
    common = sorted(set(ra) & set(rb))
    if not common:
        print("\n两份报告没有共同的题目，无法逐题对比。")
        return 0

    became_pass = [i for i in common if not ra[i]["passed"] and rb[i]["passed"]]
    became_fail = [i for i in common if ra[i]["passed"] and not rb[i]["passed"]]

    print()
    if became_pass:
        print(f"由错变对（{len(became_pass)}）：{', '.join(became_pass)}")
        for i in became_pass:
            print(f"  {i}: {ra[i].get('reasons') or '—'}")
    if became_fail:
        print(f"由对变错（{len(became_fail)}）：{', '.join(became_fail)}")
        for i in became_fail:
            print(f"  {i}: {rb[i].get('reasons')}")
    if not became_pass and not became_fail:
        print("逐题结果完全一致（分数变化只来自耗时/token）")

    only_a = sorted(set(ra) - set(rb))
    only_b = sorted(set(rb) - set(ra))
    if only_a:
        print(f"\n只在基线里的题：{', '.join(only_a)}")
    if only_b:
        print(f"只在新版里的题：{', '.join(only_b)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
