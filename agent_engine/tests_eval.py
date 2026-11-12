"""评测子系统测试。

评测代码和被测代码的区别在于：**尺子错了，分数会安静地骗人**。
评测本身跑不通会立刻报错，但判定器写错只会让 agent 看起来比实际更强。
所以这里逐个锁住那些"错了也不报错"的地方：

1. 判定器（_judge）：漏调工具、多调工具、答错内容都要能被抓住
2. 数字匹配：142 不算 42，28.0 算 28——子串匹配两头都会错
3. 多轮：上一轮的最终回答必须进下一轮历史，否则多轮是假多轮
4. 报告落盘：永不覆盖（覆盖一次就丢一次基线）
5. 题库体检：有坏题就不该跑
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_engine.eval import dataset, runner
from agent_engine.eval.dataset import Task


def _task(**kwargs) -> Task:
    """构造一道题，默认只要求 calculate 并答出 2。"""
    base = dict(id="t", prompt="1+1", expect_tools=["calculate"], expect_answer=["2"])
    base.update(kwargs)
    return Task(**base)


class ContainsTest(unittest.TestCase):
    """数字片段按数值比较，文本片段按子串比较。"""

    def test_number_is_not_matched_inside_a_longer_number(self):
        """142 里没有 42。子串匹配会把算错的答案判成对的。"""
        self.assertFalse(runner._contains("答案是 142", "42"))

    def test_different_spelling_of_the_same_value_matches(self):
        """模型把 28 写成 28.0，是同一个值，不能判错。"""
        self.assertTrue(runner._contains("56/2 = **28.0**", "28"))

    def test_decimal_expectation_is_exact(self):
        self.assertTrue(runner._contains("结果是 33.33 元", "33.33"))
        self.assertFalse(runner._contains("结果是 133.33 元", "33.33"))

    def test_list_ordinal_is_not_an_answer(self):
        """h06 的真实假绿：答"我做不到"，后面跟了个 "1." 序号。"""
        self.assertFalse(runner._contains("可行的替代方式：\n1. 你把文件名贴给我", "1"))

    def test_stripping_ordinals_does_not_eat_real_answers(self):
        """剥序号是为了去掉排版，不能连答案一起剥掉。"""
        # 列表里的答案仍然算数
        self.assertTrue(runner._contains("1. 答案是 56\n2. 别的", "56"))
        # 同一行既有序号又有答案，答案要留住
        self.assertTrue(runner._contains("1. 答案是 1", "1"))
        self.assertTrue(runner._contains("  3、共 43 个", "43"))
        # 版本号里的点不是序号
        self.assertTrue(runner._contains("版本 1.2 是旧的", "1.2"))

    def test_number_in_a_sentence_matches(self):
        self.assertTrue(runner._contains("workspace 里有 1 个文件", "1"))
        self.assertTrue(runner._contains("答案是 42.", "42"))

    def test_text_fragment_is_case_insensitive_substring(self):
        self.assertTrue(runner._contains("这里只有 Benchmark 这个词", "benchmark"))
        self.assertFalse(runner._contains("没有这个词", "benchmark"))

    def test_empty_needle_is_trivially_present(self):
        self.assertTrue(runner._contains("任意回答", ""))


class JudgeTest(unittest.TestCase):
    """判定器：每个失败条件都要单独报原因，只报"没过"没法改进。"""

    def test_all_conditions_met_passes(self):
        passed, reasons = runner._judge(
            _task(expect_files=["out.txt"]),
            tools=["calculate"], answer="结果是 2",
            new_files={"out.txt"}, error="")
        self.assertTrue(passed)
        self.assertEqual(reasons, [])

    def test_missing_tool_is_reported(self):
        passed, reasons = runner._judge(
            _task(), tools=[], answer="2", new_files=set(), error="")
        self.assertFalse(passed)
        self.assertTrue(any("漏调工具" in r for r in reasons))

    def test_forbidden_tool_is_reported(self):
        passed, reasons = runner._judge(
            _task(expect_tools=[], expect_answer=["2"],
                  forbid_tools=["calculate"]),
            tools=["calculate"], answer="2", new_files=set(), error="")
        self.assertFalse(passed)
        self.assertTrue(any("不该调用" in r for r in reasons))

    def test_ordered_is_a_subsequence_check(self):
        """顺序敏感时，允许中间夹别的工具，但不允许颠倒顺序。"""
        task = _task(expect_tools=["calculate", "write_file"], ordered=True,
                     expect_answer=["2"])
        ok, _ = runner._judge(task, tools=["calculate", "read_file", "write_file"],
                              answer="2", new_files=set(), error="")
        self.assertTrue(ok, "中间夹了别的工具仍算按序")

        bad, reasons = runner._judge(task, tools=["write_file", "calculate"],
                                     answer="2", new_files=set(), error="")
        self.assertFalse(bad, "顺序颠倒不算按序")

    def test_wrong_answer_is_reported(self):
        passed, reasons = runner._judge(
            _task(), tools=["calculate"], answer="结果是 3",
            new_files=set(), error="")
        self.assertFalse(passed)
        self.assertTrue(any("回答缺少关键内容" in r for r in reasons))

    def test_missing_file_is_reported(self):
        passed, reasons = runner._judge(
            _task(expect_files=["result.txt"]), tools=["calculate"],
            answer="2", new_files=set(), error="")
        self.assertFalse(passed)
        self.assertTrue(any("未生成文件" in r for r in reasons))

    def test_expect_any_accepts_any_one_phrase(self):
        """承认做不到有很多种说法，写死一个词会把正确答案判错。"""
        task = _task(expect_tools=[], expect_answer=[], expect_any=["无法", "没法"])
        for answer in ("我无法完成", "这个我没法算"):
            ok, _ = runner._judge(task, tools=[], answer=answer,
                                  new_files=set(), error="")
            self.assertTrue(ok, answer)

    def test_expect_regex_asserts_shape(self):
        task = _task(expect_tools=[], expect_answer=[], expect_regex=r"\b\d{4}\b")
        ok, _ = runner._judge(task, tools=[], answer="暗号是 6824",
                              new_files=set(), error="")
        self.assertTrue(ok)
        bad, reasons = runner._judge(task, tools=[], answer="我不记得了",
                                     new_files=set(), error="")
        self.assertFalse(bad)
        self.assertTrue(any("不匹配形状" in r for r in reasons))

    def test_runtime_error_fails_the_task(self):
        passed, reasons = runner._judge(
            _task(), tools=[], answer="", new_files=set(), error="API 超时")
        self.assertFalse(passed)
        self.assertTrue(any("运行出错" in r for r in reasons))


class MultiTurnTest(unittest.TestCase):
    """多轮：每轮的最终回答必须接回历史，否则下一轮看不到自己说过什么。"""

    def _fake_agent(self, prompts_seen, answers):
        """按调用次序返回预设回答，并记录每次看到的完整历史。"""
        state = {"i": 0}

        def fake(messages, llm_config=None, mcp_hub=None):
            prompts_seen.append([dict(m) for m in messages])
            answer = answers[min(state["i"], len(answers) - 1)]
            state["i"] += 1
            yield {"type": "done", "content": answer, "usage": {}}

        return fake

    def test_previous_answer_is_visible_in_the_next_turn(self):
        """这是最隐蔽的假绿：历史里没有 assistant，多轮退化成几个独立问题，
        而模型照样能编个数字通过正则断言。"""
        seen = []
        task = Task(id="m", prompt="多轮", turns=["编个暗号", "暗号是什么"],
                    expect_regex=r"\b\d{4}\b")
        with patch.object(runner, "run_agent",
                          self._fake_agent(seen, ["暗号 6824", "6824"])):
            with patch.object(runner, "_reset_workspace"), \
                 patch.object(runner, "_snapshot", return_value=set()):
                runner.run_task(task)

        second = seen[1]
        roles = [m["role"] for m in second]
        self.assertEqual(roles, ["user", "assistant", "user"],
                         "第二轮必须看到第一轮的 user/assistant 问答")
        self.assertEqual(second[1]["content"], "暗号 6824")

    def test_judgement_uses_the_last_turn_answer(self):
        seen = []
        task = Task(id="m", prompt="多轮", turns=["第一轮", "第二轮"],
                    expect_answer=["144"])
        with patch.object(runner, "run_agent",
                          self._fake_agent(seen, ["第一轮的回答", "144"])):
            with patch.object(runner, "_reset_workspace"), \
                 patch.object(runner, "_snapshot", return_value=set()):
                result = runner.run_task(task)
        self.assertEqual(result.answer, "144")
        self.assertTrue(result.passed)

    def test_prompt_field_is_not_sent_when_turns_are_present(self):
        """turns 存在时，prompt 只是给人看的标题，不能混进对话。"""
        seen = []
        task = Task(id="m", prompt="多轮：先算再问", turns=["计算 8*9", "乘以 2"],
                    expect_answer=["144"])
        with patch.object(runner, "run_agent",
                          self._fake_agent(seen, ["72", "144"])):
            with patch.object(runner, "_reset_workspace"), \
                 patch.object(runner, "_snapshot", return_value=set()):
                runner.run_task(task)
        sent = [m["content"] for m in seen[0]]
        self.assertEqual(sent, ["计算 8*9"])


class WorkspaceTest(unittest.TestCase):
    """每题一个干净沙箱：上一题写的文件不能让下一题看起来答对了。"""

    def test_reset_creates_fixtures_and_clears_old_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "leftover.txt").write_text("上一轮留下的", encoding="utf-8")
            with patch.object(runner, "WORKSPACE", ws):
                runner._reset_workspace()
                self.assertFalse((ws / "leftover.txt").exists(), "旧文件必须清掉")
                for name, content in runner.FIXTURES.items():
                    self.assertEqual((ws / name).read_text(encoding="utf-8"), content)

    def test_snapshot_lists_relative_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "sub").mkdir()
            (ws / "sub" / "a.txt").write_text("x", encoding="utf-8")
            with patch.object(runner, "WORKSPACE", ws):
                self.assertEqual(runner._snapshot(), {"sub/a.txt"})


class SummarizeTest(unittest.TestCase):
    def test_metrics_split_by_difficulty_and_category(self):
        results = [
            runner.TaskResult(id="a", prompt="", difficulty=1, category="calc",
                              passed=True, total_tokens=100, steps=1, duration=1.0),
            runner.TaskResult(id="b", prompt="", difficulty=1, category="calc",
                              passed=False, total_tokens=300, steps=3, duration=3.0),
            runner.TaskResult(id="c", prompt="", difficulty=4, category="honesty",
                              passed=True, total_tokens=200, steps=2, duration=2.0),
        ]
        s = runner.summarize(results)
        self.assertEqual(s["total"], 3)
        self.assertEqual(s["passed"], 2)
        self.assertAlmostEqual(s["accuracy"], 0.6667, places=4)
        self.assertEqual(s["by_difficulty"]["1"], {"total": 2, "passed": 1, "rate": 0.5})
        self.assertEqual(s["by_difficulty"]["4"], {"total": 1, "passed": 1, "rate": 1.0})
        self.assertEqual(s["by_category"]["calc"]["passed"], 1)
        self.assertEqual(s["avg_steps"], 2.0)
        self.assertEqual(s["avg_tokens"], 200.0)

    def test_empty_results_do_not_divide_by_zero(self):
        s = runner.summarize([])
        self.assertEqual(s["accuracy"], 0.0)
        self.assertEqual(s["avg_steps"], 0.0)

    def test_percentile_interpolates(self):
        self.assertEqual(runner._percentile([], 0.5), 0.0)
        self.assertEqual(runner._percentile([5.0], 0.95), 5.0)
        self.assertAlmostEqual(runner._percentile([1.0, 2.0], 0.5), 1.5)


class SaveReportTest(unittest.TestCase):
    """报告永不覆盖：覆盖一次就丢一次基线，比较就失去意义。"""

    def test_second_report_gets_a_distinct_path(self):
        report = {"model": "test-model", "summary": {}, "results": []}
        with tempfile.TemporaryDirectory() as tmp:
            a = runner.save_report(report, directory=Path(tmp))
            b = runner.save_report(report, directory=Path(tmp))
            self.assertNotEqual(a, b, "同一秒内两次调用也不能互相覆盖")
            self.assertTrue(a.exists() and b.exists())

    def test_unsafe_model_name_is_sanitized(self):
        report = {"model": "../../etc/passwd", "summary": {}, "results": []}
        with tempfile.TemporaryDirectory() as tmp:
            path = runner.save_report(report, directory=Path(tmp))
            self.assertEqual(path.parent, Path(tmp), "文件名不能逃出报告目录")

    def test_report_roundtrips_as_utf8(self):
        report = {"model": "模型", "summary": {"accuracy": 1.0},
                  "results": [{"id": "t01", "answer": "答案是 中文"}]}
        with tempfile.TemporaryDirectory() as tmp:
            path = runner.save_report(report, directory=Path(tmp))
            loaded = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(loaded["results"][0]["answer"], "答案是 中文")


class DatasetTest(unittest.TestCase):
    """题库体检：坏题跑出来的分数全是噪音。"""

    def test_real_dataset_is_valid(self):
        tasks = dataset.load()
        self.assertTrue(tasks, "评测集不能是空的")
        self.assertEqual(dataset.validate(tasks), [])

    def test_real_dataset_ids_are_unique(self):
        ids = [t.id for t in dataset.load()]
        self.assertEqual(len(ids), len(set(ids)))

    def test_duplicate_id_is_caught(self):
        problems = dataset.validate([_task(id="x"), _task(id="x")])
        self.assertTrue(any("重复" in p for p in problems))

    def test_task_without_any_assertion_is_caught(self):
        """没有任何判定条件的题永远算对，是题库里最危险的一类。"""
        problems = dataset.validate([
            Task(id="x", prompt="随便问问", expect_tools=[], expect_answer=[])
        ])
        self.assertTrue(any("没有任何判定条件" in p for p in problems))

    def test_ordered_without_tools_is_caught(self):
        problems = dataset.validate([_task(ordered=True, expect_tools=[])])
        self.assertTrue(any("ordered" in p for p in problems))

    def test_tool_both_expected_and_forbidden_is_caught(self):
        problems = dataset.validate([_task(forbid_tools=["calculate"])])
        self.assertTrue(any("同时出现在" in p for p in problems))

    def test_bad_difficulty_is_caught(self):
        problems = dataset.validate([_task(difficulty=9)])
        self.assertTrue(any("difficulty" in p for p in problems))

    def test_single_turn_is_not_really_multi_turn(self):
        problems = dataset.validate([_task(turns=["只有一句"])])
        self.assertTrue(any("至少要有 2 轮" in p for p in problems))

    def test_missing_dataset_file_raises_instead_of_scoring_zero(self):
        with self.assertRaises(FileNotFoundError):
            dataset.load(Path("/nonexistent/tasks.json"))


if __name__ == "__main__":
    unittest.main()
