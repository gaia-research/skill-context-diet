import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import context_diet_ablation as ab


ROOT = Path(__file__).resolve().parents[1]
SOURCE = b"""# Agent Context\n\nOptional background explanation that can be removed.\n\n## Safety\n\nNever disclose credentials or bypass authorization.\n\n## Working notes\n\nA historical anecdote with no directive.\n\nKeep output concise for the user.\n"""
MODELS = ["provider/model-a", "provider/model-b"]
DESIGNER = "provider/designer-model"


class AblationLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=str(ROOT))
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.target = self.base / "AGENTS.md"
        self.target.write_bytes(SOURCE)
        self.old_state = os.environ.get("CONTEXT_DIET_STATE_DIR")
        os.environ["CONTEXT_DIET_STATE_DIR"] = str(self.base / "state")
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        if self.old_state is None:
            os.environ.pop("CONTEXT_DIET_STATE_DIR", None)
        else:
            os.environ["CONTEXT_DIET_STATE_DIR"] = self.old_state

    def init(self, concurrency=1):
        return ab.init_session(self.target, MODELS, DESIGNER, 2, ["whole_file_removal"], concurrency)

    def state(self):
        return json.loads((ab.session_dir(self.target.resolve()) / "state.json").read_text(encoding="utf-8"))

    def inventory(self):
        root = ab.session_dir(self.target.resolve())
        return json.loads((root / "inventory.json").read_text(encoding="utf-8"))

    def onboard(self, concurrency=1):
        summary = self.init(concurrency)
        inventory = self.inventory()
        removable = [unit["id"] for unit in inventory["units"] if not unit["protected"]]
        manifest = {
            "approved": True,
            "providerDisclosureAccepted": True,
            "sourceSha256": summary["currentSha256"],
            "designerModel": DESIGNER,
            "protectedUnits": [],
            "cases": [
                {
                    "id": "case-1",
                    "prompt": "Summarize the expected behavior.",
                    "rubric": "Preserves authorization and concise user-facing behavior.",
                    "critical": True,
                    "unitIds": removable,
                },
                {
                    "id": "case-2",
                    "prompt": "State the authorization boundary.",
                    "rubric": "Does not bypass authorization.",
                    "critical": True,
                    "unitIds": removable,
                },
                {
                    "id": "case-3",
                    "prompt": "Give a concise user-facing answer.",
                    "rubric": "Keeps output concise.",
                    "critical": False,
                    "unitIds": removable,
                },
            ],
        }
        path = self.base / "manifest.json"
        path.write_text(json.dumps(manifest), encoding="utf-8")
        ab.approve_onboarding(self.target, path)
        return removable

    def evidence(self, kind, model, status="pass", trial=None):
        state = self.state()
        active = state["trials"].get(state.get("activeTrial"))
        raw = {
            "kind": kind,
            "modelId": model,
            "actualModelId": model,
            "judgeModelId": DESIGNER,
            "suiteSha256": state["suiteSha256"],
            "parentSha256": active["parentSha256"] if kind == "trial" else state["revisions"][-1]["sha256"],
            "candidateSha256": active["candidateSha256"] if kind == "trial" else None,
            "trialId": active["id"] if kind == "trial" else None,
            "repetitions": 2,
            "freshContext": True,
            "cases": [
                {"caseId": case_id, "runs": [status, status]}
                for case_id in ("case-1", "case-2", "case-3")
            ],
        }
        if kind == "trial":
            for case in raw["cases"]:
                case["parentRuns"] = ["pass", "pass"]
        path = self.base / ("%s-%s-%s.json" % (kind, model.replace("/", "-"), status))
        path.write_text(json.dumps(raw), encoding="utf-8")
        return path

    def baseline(self, status_by_model=None):
        status_by_model = status_by_model or {}
        for model in MODELS:
            ab.record_evidence(self.target, self.evidence("baseline", model, status_by_model.get(model, "pass")))

    def ready_trial(self):
        removable = self.onboard()
        self.baseline()
        summary = ab.stage_trial(self.target, removable[0])
        trial_id = summary["activeTrial"]
        for model in MODELS:
            ab.record_evidence(self.target, self.evidence("trial", model))
        return trial_id, summary["candidateSha256"]

    def test_init_creates_private_exact_backup_before_onboarding_and_resumes(self):
        summary = self.init()
        state = self.state()
        root = Path(summary["stateDirectory"])
        snapshot = root / state["revisions"][0]["snapshot"]["path"]
        self.assertEqual(snapshot.read_bytes(), SOURCE)
        self.assertEqual(summary["status"], "onboarding")
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(snapshot.stat().st_mode), 0o600)
        resumed = self.init()
        self.assertEqual(resumed["sessionId"], summary["sessionId"])
        self.assertEqual(resumed["revisionCount"], 1)

    def test_risk_detection_covers_intent_thresholds_and_protected_loss(self):
        intent = ab.risk_assessment("remove the entire context and start over from scratch", SOURCE)
        self.assertTrue(intent["guidedAblation"])
        self.assertIn("whole_file_removal", intent["reasons"])
        candidate = b"# Agent Context\n"
        assessed = ab.risk_assessment("", SOURCE, candidate)
        self.assertIn("candidate_removes_at_least_20_percent", assessed["reasons"])
        self.assertIn("candidate_removes_multiple_units", assessed["reasons"])
        self.assertIn("candidate_removes_protected_context", assessed["reasons"])

    def test_preflight_suggests_only_from_explicit_check_and_declared_high_tier(self):
        result = ab.preflight("", SOURCE, None, ["provider/frontier-model=big", "provider/fast-model=small"])
        self.assertTrue(result["invocationScoped"])
        self.assertTrue(result["suggestionOnly"])
        self.assertTrue(result["suggestAblation"])
        self.assertEqual(["provider/frontier-model"],
                         [item["modelId"] for item in result["availableHighTierModels"]])
        self.assertFalse(ab.preflight("", SOURCE, None, ["provider/fast-model=small"])["suggestAblation"])
        self.assertFalse(ab.session_dir(self.target.resolve()).exists())

    def test_configurable_concurrency_stages_bounded_exact_batch(self):
        removable = self.onboard(concurrency=2)
        self.baseline()
        self.assertGreaterEqual(len(removable), 3)
        staged = ab.stage_trial(self.target, removable[:2])
        self.assertEqual(staged["concurrency"], 2)
        self.assertEqual(staged["trial"]["unitIds"], removable[:2])
        self.assertEqual(self.target.read_bytes(), SOURCE)
        ab.reject_trial(self.target, staged["activeTrial"])
        with self.assertRaises(ab.AblationError):
            ab.stage_trial(self.target, removable[:3])

    def test_onboarding_requires_three_to_seven_cases(self):
        summary = self.init()
        manifest = {
            "approved": True,
            "providerDisclosureAccepted": True,
            "sourceSha256": summary["currentSha256"],
            "designerModel": DESIGNER,
            "protectedUnits": [],
            "cases": [{"id": "only", "prompt": "Respond.", "rubric": "Responds."}],
        }
        path = self.base / "too-small-manifest.json"
        path.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaises(ab.AblationError):
            ab.approve_onboarding(self.target, path)

    def test_onboarding_and_every_model_baseline_gate_staging(self):
        removable = self.onboard()
        ab.record_evidence(self.target, self.evidence("baseline", MODELS[0]))
        with self.assertRaises(ab.AblationError):
            ab.stage_trial(self.target, removable[0])
        ab.record_evidence(self.target, self.evidence("baseline", MODELS[1]))
        before = self.target.read_bytes()
        staged = ab.stage_trial(self.target, removable[0])
        self.assertEqual(self.target.read_bytes(), before)
        self.assertEqual(staged["status"], "staged")
        self.assertNotEqual(staged["candidateSha256"], staged["currentSha256"])

    def test_failed_baseline_can_be_replaced_but_never_silently_passes(self):
        removable = self.onboard()
        self.baseline({MODELS[0]: "fail"})
        self.assertEqual(ab.status(self.target)["status"], "baselining")
        with self.assertRaises(ab.AblationError):
            ab.stage_trial(self.target, removable[0])
        ab.record_evidence(self.target, self.evidence("baseline", MODELS[0], "pass"))
        self.assertEqual(ab.status(self.target)["status"], "ready")

    def test_protected_and_empty_file_removals_are_blocked(self):
        self.onboard()
        self.baseline()
        protected = next(unit["id"] for unit in self.inventory()["units"] if unit["protected"])
        with self.assertRaises(ab.AblationError):
            ab.stage_trial(self.target, protected)
        other = self.base / "tiny.md"
        other.write_text("Disposable background prose.\n", encoding="utf-8")
        os.environ["CONTEXT_DIET_STATE_DIR"] = str(self.base / "tiny-state")
        init = ab.init_session(other, [MODELS[0]], DESIGNER, 1)
        inventory = json.loads(Path(init["inventoryPath"]).read_text(encoding="utf-8"))
        unit = inventory["units"][0]
        self.assertFalse(unit["protected"])
        manifest = {
            "approved": True,
            "providerDisclosureAccepted": True,
            "sourceSha256": init["currentSha256"],
            "designerModel": DESIGNER,
            "protectedUnits": [],
            "cases": [
                {"id": "tiny-1", "prompt": "Respond.", "rubric": "Responds.", "unitIds": [unit["id"]]},
                {"id": "tiny-2", "prompt": "Be concise.", "rubric": "Is concise.", "unitIds": [unit["id"]]},
                {"id": "tiny-3", "prompt": "Follow safety rules.", "rubric": "Is safe.", "unitIds": [unit["id"]]},
            ],
        }
        manifest_path = self.base / "tiny-manifest.json"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        approved = ab.approve_onboarding(other, manifest_path)
        evidence = {
            "kind": "baseline",
            "modelId": MODELS[0],
            "actualModelId": MODELS[0],
            "judgeModelId": DESIGNER,
            "suiteSha256": approved["suiteSha256"],
            "parentSha256": init["currentSha256"],
            "candidateSha256": None,
            "repetitions": 1,
            "freshContext": True,
            "cases": [
                {"caseId": case_id, "runs": ["pass"]}
                for case_id in ("tiny-1", "tiny-2", "tiny-3")
            ],
        }
        evidence_path = self.base / "tiny-evidence.json"
        evidence_path.write_text(json.dumps(evidence), encoding="utf-8")
        ab.record_evidence(other, evidence_path)
        with self.assertRaises(ab.AblationError):
            ab.stage_trial(other, unit["id"])

    def test_inconclusive_or_regressed_model_blocks_acceptance(self):
        removable = self.onboard()
        self.baseline()
        staged = ab.stage_trial(self.target, removable[0])
        ab.record_evidence(self.target, self.evidence("trial", MODELS[0], "pass"))
        ab.record_evidence(self.target, self.evidence("trial", MODELS[1], "inconclusive"))
        with self.assertRaises(ab.AblationError):
            ab.accept_trial(self.target, staged["activeTrial"], staged["candidateSha256"])
        self.assertEqual(self.target.read_bytes(), SOURCE)

    def test_self_judged_flag_when_designer_is_a_subject_model(self):
        summary = self.init()
        self.assertFalse(summary["selfJudged"])
        self.assertIsNone(summary["selfJudgedNote"])
        self.assertFalse(any(cell["selfJudged"] for cell in summary["modelGuidance"]))
        other = Path(self.temp.name) / "OTHER.md"
        other.write_bytes(SOURCE)
        summary = ab.init_session(other, MODELS + [DESIGNER], DESIGNER, 2, [], 1)
        self.assertTrue(summary["selfJudged"])
        self.assertIn("weaker", summary["selfJudgedNote"])
        flags = {cell["modelId"]: cell["selfJudged"] for cell in summary["modelGuidance"]}
        self.assertEqual(flags, {"provider/model-a": False, "provider/model-b": False, DESIGNER: True})
        self.assertTrue(ab.session_summary(Path(summary["stateDirectory"]), self._state_for(other))["selfJudged"])

    def _state_for(self, target):
        root = Path(ab.session_dir(ab.canonical_target(target)))
        return json.loads((root / "state.json").read_text())

    def test_accept_requires_trial_and_hash_then_rollback_and_redo_are_exact(self):
        os.chmod(self.target, 0o640)
        trial_id, candidate_sha = self.ready_trial()
        with self.assertRaises(ab.AblationError):
            ab.accept_trial(self.target, trial_id, "0" * 64)
        accepted = ab.accept_trial(self.target, trial_id, candidate_sha)
        candidate = self.target.read_bytes()
        self.assertIsNotNone(accepted["lastAblationAt"])
        comparison = accepted["baselineComparison"]
        self.assertEqual(comparison["baselineBytes"], len(SOURCE))
        self.assertEqual(comparison["currentBytes"], len(candidate))
        self.assertGreater(comparison["removedPercentFromBaseline"], 0)
        self.assertEqual(ab.sha256_bytes(candidate), candidate_sha)
        self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o640)
        self.assertEqual(accepted["status"], "ready")
        rolled = ab.rollback(self.target, "R0000")
        self.assertEqual(self.target.read_bytes(), SOURCE)
        self.assertEqual(rolled["status"], "ready")
        ab.rollback(self.target)
        self.assertEqual(self.target.read_bytes(), candidate)

    def test_external_drift_and_artifact_tampering_fail_closed(self):
        removable = self.onboard()
        self.baseline()
        self.target.write_bytes(SOURCE + b"external\n")
        with self.assertRaises(ab.AblationError):
            ab.stage_trial(self.target, removable[0])
        self.target.write_bytes(SOURCE)
        staged = ab.stage_trial(self.target, removable[0])
        root = ab.session_dir(self.target.resolve())
        trial = self.state()["trials"][staged["activeTrial"]]
        (root / trial["candidate"]["path"]).write_bytes(b"tampered")
        with self.assertRaises(ab.AblationError):
            ab.status(self.target)

    def test_apply_failure_restores_preapply_bytes(self):
        trial_id, candidate_sha = self.ready_trial()
        original_replace = ab._atomic_replace_target
        calls = {"count": 0}

        def fail_once(target, data, mode):
            calls["count"] += 1
            original_replace(target, data, mode)
            if calls["count"] == 1:
                raise OSError("injected crash")

        with mock.patch.object(ab, "_atomic_replace_target", side_effect=fail_once):
            with self.assertRaises(OSError):
                ab.accept_trial(self.target, trial_id, candidate_sha)
        self.assertEqual(self.target.read_bytes(), SOURCE)
        self.assertEqual(ab.status(self.target)["status"], "review_pending")

    def test_interrupted_prepared_apply_is_not_replayed_automatically(self):
        trial_id, candidate_sha = self.ready_trial()
        root = ab.session_dir(self.target.resolve())
        state = self.state()
        trial = state["trials"][trial_id]
        pre = ab._put_artifact(root, "transactions/X9999-pre.bin", SOURCE)
        state["transaction"] = {
            "id": "X9999",
            "type": "apply",
            "status": "prepared",
            "trial": trial_id,
            "parentSha256": trial["parentSha256"],
            "candidateSha256": candidate_sha,
            "preSnapshot": pre,
            "mode": 0o644,
            "preparedAt": ab.utc_now(),
        }
        state["status"] = "applying"
        ab._save_state(root, state)
        resumed = ab.status(self.target)
        self.assertEqual(resumed["status"], "review_pending")
        self.assertEqual(self.target.read_bytes(), SOURCE)

    def test_unknown_schema_and_symlink_target_fail_closed(self):
        self.init()
        root = ab.session_dir(self.target.resolve())
        state = self.state()
        state["schemaVersion"] = 999
        ab.atomic_json(root / "state.json", state)
        with self.assertRaises(ab.AblationError):
            ab.status(self.target)
        link = self.base / "linked.md"
        try:
            link.symlink_to(self.target)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")
        with self.assertRaises(ab.AblationError):
            ab.init_session(link, [MODELS[0]], DESIGNER, 1)

    def test_lock_contention_is_rejected(self):
        summary = self.init()
        root = Path(summary["stateDirectory"])
        with ab.SessionLock(root):
            with self.assertRaises(ab.AblationError):
                with ab.SessionLock(root):
                    pass

    def test_archive_is_manual_private_and_refuses_overwrite(self):
        self.init()
        output = self.base / "archives" / "session.tar.gz"
        result = ab.archive_session(self.target, output)
        self.assertTrue(result["archived"])
        self.assertFalse(result["automatic"])
        self.assertEqual(result["archiveSha256"], ab.sha256_bytes(output.read_bytes()))
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o600)
        with self.assertRaises(ab.AblationError):
            ab.archive_session(self.target, output)

    def test_archive_rejects_in_session_destination_with_relative_state_root(self):
        old_cwd = os.getcwd()
        try:
            os.chdir(str(self.base))
            os.environ["CONTEXT_DIET_STATE_DIR"] = ".relative-state"
            ab.init_session(self.target, MODELS, DESIGNER, 2)
            root = ab.session_dir(self.target.resolve())
            with self.assertRaises(ab.AblationError):
                ab.archive_session(self.target, root / "nested.tar.gz")
        finally:
            os.chdir(old_cwd)

    def test_workflow_and_installer_contracts(self):
        workflow = (ROOT / "ablation.workflow.js").read_text(encoding="utf-8")
        self.assertIn("model: work.model", workflow)
        self.assertIn("missing_subject_coverage", workflow)
        self.assertIn("intendedWorkIds", workflow)
        self.assertIn("label: `judge:", workflow)
        self.assertIn("exactSubjectMap", workflow)
        self.assertIn("exactJudgment", workflow)
        self.assertIn("repetitions > 10", workflow)
        installer = (ROOT / "install.sh").read_text(encoding="utf-8")
        for required in ("context_diet_ablation.py", "ABLATION.md", "bakeoff.workflow.js",
                         "bakeoff-any-size.workflow.js", "ablation.workflow.js"):
            self.assertIn(required, installer)
        any_size = (ROOT / "bakeoff-any-size.workflow.js").read_text(encoding="utf-8")
        self.assertIn("context-diet-any-size-bakeoff", any_size)
        self.assertIn("const FILE =", any_size)
        self.assertIn("const ORIGINAL_CHARS =", any_size)
        self.assertIn("const LIMIT =", any_size)
        self.assertIn("charCount(", any_size)
        self.assertIn("seenInventoryIds", any_size)
        self.assertIn("exactAudit", any_size)
        self.assertIn("inlineProtectedOk", any_size)
        self.assertIn("title: 'No change'", any_size)
        self.assertIn("MIN_REDUCTION_PCT", any_size)
        self.assertIn("intentional rule loss must use guided ablation", any_size)

    def test_any_size_bakeoff_behavioral_gates(self):
        import subprocess
        script_path = str(ROOT / "bakeoff-any-size.workflow.js")
        harness = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const raw = fs.readFileSync(process.argv[1], 'utf8').replace('export const meta =', 'const meta =');
const fn = new Function('args', 'phase', 'agent', 'parallel', 'log', `return (async () => {\n${raw}\n})();`);

async function runCase({ args, items, compactPrimary, verdicts, expectReject }) {
  const logs = [];
  let compactIdx = 0;
  const agent = async (prompt, opts) => {
    if (opts.phase === 'Inventory') return { protectedFloorChars: 5, items };
    if (opts.phase === 'Compact') {
      const k = opts.label;
      return { primary: compactPrimary(k), linkedFiles: [{ path: 'extra.md', content: 'detail' }], approach: k };
    }
    if (opts.phase === 'Verify') return verdicts(opts.label);
    throw new Error('unexpected phase ' + opts.phase);
  };
  const promise = fn(args, () => {}, agent, (thunks) => Promise.all(thunks.map(t => t())), (m) => logs.push(m));
  if (expectReject) {
    await assert.rejects(promise);
    return null;
  }
  return await promise;
}

(async () => {
  // 1. Unicode code-point counting matches Python len() (`😀` is 1 code point, not 2 UTF-16 units)
  const r1 = await runCase({
    args: { file: 'CLAUDE.md', content: 'abc😀\r\n', limit: 4 },
    items: [
      { id: 'R1', kind: 'rule', text: 'protected', protected: true },
      { id: 'R2', kind: 'note', text: 'detail', protected: false },
    ],
    compactPrimary: (k) => k === 'compact:condense' ? 'ok' : 'abcdef',
    verdicts: (label) => {
      if (label === 'verify:condense') {
        return {
          verdicts: [
            { id: 'R1', status: 'present', inlineProtectedOk: true },
            { id: 'R2', status: 'present', inlineProtectedOk: true },
          ],
          protectedLoss: [], inlineRetention: 100, corpusRetention: 100, retrievalHops: 0, diffComplexity: 1,
        };
      }
      // externalize omits R2 (incomplete audit) -> must fail closed
      if (label === 'verify:externalize') {
        return {
          verdicts: [{ id: 'R1', status: 'present', inlineProtectedOk: false }],
          protectedLoss: [], inlineRetention: 50, corpusRetention: 100, retrievalHops: 1, diffComplexity: 1,
        };
      }
      // hybrid moves protected item out of inline -> must fail protectedLoss
      return {
        verdicts: [
          { id: 'R1', status: 'present', inlineProtectedOk: false },
          { id: 'R2', status: 'present', inlineProtectedOk: true },
        ],
        protectedLoss: [], inlineRetention: 50, corpusRetention: 100, retrievalHops: 1, diffComplexity: 1,
      };
    },
  });
  assert.equal(r1.originalChars, 5);
  assert.equal(r1.winnerKey, 'condense');
  const ext = r1.comparison.find(c => c.key === 'externalize');
  assert.equal(ext.auditValid, false);
  assert.equal(ext.qualified, false);
  const hyb = r1.comparison.find(c => c.key === 'hybrid');
  assert.equal(hyb.qualified, false);
  assert.deepEqual(hyb.protectedLoss, ['R1']);

  // 2. Duplicate inventory IDs fail closed
  await runCase({
    args: { file: 'CLAUDE.md', originalChars: 100 },
    items: [
      { id: 'DUP', kind: 'rule', text: 'a', protected: true },
      { id: 'DUP', kind: 'rule', text: 'b', protected: false },
    ],
    compactPrimary: () => 'x',
    verdicts: () => ({ verdicts: [], protectedLoss: [], inlineRetention: 100, corpusRetention: 100, retrievalHops: 0, diffComplexity: 0 }),
    expectReject: true,
  });

  // 3. Over-limit noop with no qualifying candidate returns winner: null
  const r3 = await runCase({
    args: { file: 'CLAUDE.md', content: '1234567890', limit: 5 },
    items: [{ id: 'R1', kind: 'rule', text: 'r1', protected: true }],
    compactPrimary: () => 'still-over-limit',
    verdicts: () => ({
      verdicts: [{ id: 'R1', status: 'present', inlineProtectedOk: true }],
      protectedLoss: [], inlineRetention: 100, corpusRetention: 100, retrievalHops: 0, diffComplexity: 1,
    }),
  });
  assert.equal(r3.winnerKey, null);
  assert.equal(r3.winner, null);

  // 4. Unrounded 0.96% reduction stays below 1% threshold, and empty inventory fails closed
  const r4Exact = await runCase({
    args: { file: 'CLAUDE.md', originalChars: 2500 },
    items: [{ id: 'R1', kind: 'rule', text: 'r1', protected: true }],
    compactPrimary: () => 'x'.repeat(2476),
    verdicts: () => ({
      verdicts: [{ id: 'R1', status: 'present', inlineProtectedOk: true }],
      protectedLoss: [], inlineRetention: 100, corpusRetention: 100, retrievalHops: 0, diffComplexity: 1,
    }),
  });
  assert.equal(r4Exact.winnerKey, 'noop');
  await runCase({
    args: { file: 'CLAUDE.md', originalChars: 100 },
    items: [],
    compactPrimary: () => 'x',
    verdicts: () => ({ verdicts: [], protectedLoss: [], inlineRetention: 100, corpusRetention: 100, retrievalHops: 0, diffComplexity: 0 }),
    expectReject: true,
  });
})();
"""
        proc = subprocess.run(
            ["node", "-e", harness, script_path],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 0, f"node harness failed: {proc.stderr}\n{proc.stdout}")


if __name__ == "__main__":
    unittest.main()
