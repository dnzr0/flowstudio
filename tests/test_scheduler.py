import tempfile
import threading
import unittest
from collections import Counter
from pathlib import Path

from flowstudio.accounts import Account, BudgetStore, make_accounts
from flowstudio.flow_client import FakeFlowClient, FlowBlocked, FlowClient, FlowError, LoginRequired
from flowstudio.scheduler import generate_all, segment_path


def tiny_writer(label, path):
    Path(path).write_bytes(b"video " + label.encode())
    return Path(path)


class Env(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.out = self.tmp / "run"
        self.budget = BudgetStore(self.tmp / "budget.json")
        self.accounts = make_accounts(["A", "B", "C", "D", "E"], self.tmp / "profiles")
        self.logs = []
        self.generated = Counter()  # which shots were really produced, and how often
        self.created = []

    def prompts(self, n):
        return [f"Shot {i} of {n}: something happens." for i in range(1, n + 1)]

    def writer(self, label, path):
        self.generated[label] += 1
        return tiny_writer(label, path)

    def factory(self, capacity=5, **kw):
        def make(account):
            client = FakeFlowClient(account, capacity=capacity, delay=0.01, writer=self.writer, **kw)
            self.created.append(client)
            return client
        return make

    def run_all(self, n=8, factory=None, accounts=None, **kw):
        return generate_all(self.prompts(n), self.out, accounts or self.accounts, factory or self.factory(),
                            self.budget, log=self.logs.append, **kw)


class Distribution(Env):
    def test_everything_is_generated_exactly_once(self):
        report = self.run_all(8)
        self.assertTrue(report.complete)
        self.assertEqual(sorted(self.generated), [f"Shot {i}" for i in range(1, 9)])
        self.assertTrue(all(c == 1 for c in self.generated.values()), self.generated)
        self.assertTrue(all(segment_path(self.out, i).exists() for i in range(1, 9)))

    def test_accounts_are_rotated_when_each_has_only_a_few_credits(self):
        report = self.run_all(8, factory=self.factory(capacity=2), parallel=2)
        self.assertTrue(report.complete)
        used = [a.name for a in self.accounts if self.budget.used(a.name) > 0]
        self.assertGreaterEqual(len(used), 4)  # 8 shots at 2 per account need at least 4 accounts
        self.assertTrue(all(self.budget.used(a.name) <= 2 for a in self.accounts))
        self.assertTrue(report.exhausted)  # accounts that hit the limit were retired for the day

    def test_when_all_credits_are_gone_finished_shots_stay_and_the_rest_is_reported(self):
        report = self.run_all(8, factory=self.factory(capacity=1), accounts=self.accounts[:3])
        self.assertFalse(report.complete)
        self.assertEqual(len(report.missing), 5)
        self.assertEqual(report.exhausted, ["A", "B", "C"])
        self.assertTrue(all(self.budget.is_exhausted(n) for n in "ABC"))
        self.assertEqual(sum(1 for i in range(1, 9) if segment_path(self.out, i).exists()), 3)

    def test_a_shot_that_hit_the_limit_is_taken_over_by_another_account(self):
        report = self.run_all(4, factory=self.factory(capacity=1), accounts=self.accounts[:4], parallel=1)
        self.assertTrue(report.complete)
        self.assertTrue(all(c == 1 for c in self.generated.values()))

    def test_accounts_exhausted_earlier_today_are_not_even_opened(self):
        self.budget.mark_exhausted("A")
        self.budget.mark_exhausted("B")
        self.run_all(4)
        opened = {c.account.name for c in self.created}
        self.assertFalse(opened & {"A", "B"})

    def test_resume_skips_finished_shots(self):
        (self.out / "segments").mkdir(parents=True)
        for i in (1, 2, 3):
            tiny_writer("old", segment_path(self.out, i))
        report = self.run_all(8)
        self.assertTrue(report.complete)
        self.assertEqual(sorted(self.generated), [f"Shot {i}" for i in range(4, 9)])
        self.assertEqual(segment_path(self.out, 1).read_bytes(), b"video old")  # untouched


class Failures(Env):
    def test_a_failed_shot_is_retried_and_then_succeeds(self):
        report = self.run_all(4, factory=self.factory(fail_on={3}), accounts=self.accounts[:1], parallel=1)
        self.assertTrue(report.complete)
        self.assertEqual(report.errors, {})
        self.assertTrue(any("will retry" in l for l in self.logs))

    def test_a_shot_that_keeps_failing_is_given_up_without_blocking_the_others(self):
        class NeverShot2(FakeFlowClient):
            def generate(self, prompt, out_path):
                if "Shot 2 of" in prompt:
                    raise FlowError("this prompt is rejected")
                return super().generate(prompt, out_path)

        factory = lambda a: NeverShot2(a, capacity=9, delay=0, writer=self.writer)
        report = self.run_all(4, factory=factory, accounts=self.accounts[:2], max_attempts=3)
        self.assertEqual(report.missing, [2])
        self.assertIn("rejected", report.errors[2])
        self.assertEqual(sorted(self.generated), ["Shot 1", "Shot 3", "Shot 4"])

    def test_when_flow_blocks_automation_the_account_is_left_alone_and_nothing_is_retried(self):
        calls = Counter()

        class Blocked(FakeFlowClient):
            def generate(self, prompt, out_path):
                calls[self.account.name] += 1
                raise FlowBlocked("unusual activity")

        factory = lambda a: Blocked(a, writer=self.writer) if a.name in "AB" else FakeFlowClient(
            a, capacity=9, delay=0, writer=self.writer)
        report = self.run_all(4, factory=factory, accounts=self.accounts[:3], parallel=1)
        self.assertTrue(report.complete)  # account C did the work
        self.assertEqual(report.blocked, ["A", "B"])
        self.assertEqual(calls, {"A": 1, "B": 1})  # one refusal each, no hammering
        self.assertTrue(self.budget.is_blocked("A") and self.budget.is_exhausted("A"))
        self.assertFalse(self.budget.is_blocked("C"))
        again = self.run_all(4, factory=factory, accounts=self.accounts[:2])  # the same day: A and B are not even opened
        self.assertEqual(calls, {"A": 1, "B": 1})
        self.assertTrue(again.complete)  # everything already exists

    def test_if_every_account_is_blocked_the_run_stops_cleanly(self):
        class Blocked(FakeFlowClient):
            def generate(self, prompt, out_path):
                raise FlowBlocked("unusual activity")

        report = self.run_all(4, factory=lambda a: Blocked(a), accounts=self.accounts[:2])
        self.assertFalse(report.complete)
        self.assertEqual(report.blocked, ["A", "B"])
        self.assertEqual(len(report.missing), 4)

    def test_unexpected_exceptions_never_crash_the_run(self):
        """Playwright errors that are not FlowErrors (timeouts, a closed browser) used to escape and kill everything."""
        state = {"crashed": False}

        class Crashy(FakeFlowClient):
            def generate(self, prompt, out_path):
                if "Shot 2 of" in prompt and not state["crashed"]:
                    state["crashed"] = True
                    raise TimeoutError("Timeout 30000ms exceeded.")
                return super().generate(prompt, out_path)

        class BrokenStart(FakeFlowClient):
            def open(self):
                raise RuntimeError("browser closed unexpectedly")

        def factory(a):
            if a.name == "B":
                return BrokenStart(a, writer=self.writer)
            return Crashy(a, capacity=9, delay=0, writer=self.writer)

        report = self.run_all(4, factory=factory, accounts=self.accounts[:3])
        self.assertTrue(report.complete)  # shot 2 was retried, and account B's failure only skipped B
        self.assertTrue(any("cannot start" in l and "[B]" in l for l in self.logs))
        self.assertTrue(any("will retry" in l for l in self.logs))

    def test_an_account_that_is_not_signed_in_is_reported_and_the_others_carry_on(self):
        class SignedOut(FakeFlowClient):
            def open(self):
                raise LoginRequired("not signed in")

        factory = lambda a: SignedOut(a, writer=self.writer) if a.name == "B" else FakeFlowClient(
            a, capacity=9, delay=0, writer=self.writer)
        report = self.run_all(6, factory=factory, accounts=self.accounts[:3])
        self.assertTrue(report.complete)
        self.assertEqual(report.login_needed, ["B"])

    def test_every_opened_client_is_closed_even_after_errors(self):
        class Tracking(FakeFlowClient):
            closed = 0

            def close(self):
                Tracking.closed += 1

        made = []
        def factory(a):
            c = Tracking(a, capacity=1, delay=0, writer=self.writer)
            made.append(c)
            return c

        self.run_all(5, factory=factory, accounts=self.accounts[:3])
        self.assertEqual(Tracking.closed, len(made))

    def test_stop_prevents_further_work(self):
        stop = threading.Event()
        stop.set()
        report = self.run_all(4, stop=stop)
        self.assertEqual(len(report.missing), 4)
        self.assertEqual(sum(self.generated.values()), 0)

    def test_stop_in_the_middle(self):
        stop = threading.Event()

        def writer(label, path):
            stop.set()  # the user presses Stop while the first shot is being made
            return self.writer(label, path)

        factory = lambda a: FakeFlowClient(a, capacity=9, delay=0, writer=writer)
        report = self.run_all(6, factory=factory, accounts=self.accounts[:1], stop=stop)
        self.assertEqual(len(report.missing), 5)  # the running shot finished, nothing more started

    def test_progress_is_reported(self):
        seen = []
        self.run_all(4, progress=lambda d, t: seen.append((d, t)))
        self.assertEqual(seen[0], (0, 4))
        self.assertEqual(seen[-1], (4, 4))
        self.assertEqual([d for d, _ in seen], sorted(d for d, _ in seen))


if __name__ == "__main__":
    unittest.main()
