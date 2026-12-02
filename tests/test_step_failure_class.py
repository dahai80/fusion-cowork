# Tests for step-level semantic failure classification (engine/step_failure_class.py) and its
# wiring into WorkflowStep / ops telemetry / runs API serialization.
from fusion_cowork.engine.node import BaseNode, NodeResult, NodeStatus
from fusion_cowork.engine.step_failure_class import (
    CLASS_BUSINESS,
    CLASS_MODEL,
    CLASS_SPEC,
    CLASS_TIMEOUT,
    CLASS_TOOL,
    CLASS_UNKNOWN,
    classify_step_failure,
)
from fusion_cowork.engine.workflow import Workflow, WorkflowEngine


class _FailNode(BaseNode):
    name = "fail_plain"

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._err = "boom"

    async def execute(self, inputs):
        return NodeResult(status=NodeStatus.FAILED, error=self._err)


class TestClassify:
    def test_timeout(self):
        assert classify_step_failure("TimeoutError", "anything") == CLASS_TIMEOUT

    def test_model_json_parse(self):
        assert classify_step_failure("JSONDecodeError", "Expecting value: line 1 column 1") == CLASS_MODEL
        assert classify_step_failure("", "failed to parse JSON from judge output") == CLASS_MODEL
        assert classify_step_failure("BusinessFailure", "model serving unavailable (mlx)") == CLASS_MODEL

    def test_model_rate_limit(self):
        assert classify_step_failure("Exception", "upstream returned 429 rate limit exceeded") == CLASS_MODEL

    def test_spec_missing_param(self):
        assert classify_step_failure("BusinessFailure", "verify_objective 参数 rubric 必填 (非空数组)") == CLASS_SPEC
        assert classify_step_failure("ValueError", "missing required parameter 'objective'") == CLASS_SPEC
        assert classify_step_failure("", "schema validation failed for params") == CLASS_SPEC

    def test_tool_exit_code(self):
        assert classify_step_failure("BusinessFailure", "command exited with exit code: 2") == CLASS_TOOL
        assert classify_step_failure("OSError", "") == CLASS_TOOL
        assert classify_step_failure("FileNotFoundError", "stat failed") == CLASS_TOOL
        assert classify_step_failure("", "connection refused to upstream service") == CLASS_TOOL

    def test_business_fallback(self):
        assert classify_step_failure("BusinessFailure", "custom node decided the input was bad") == CLASS_BUSINESS

    def test_unknown(self):
        assert classify_step_failure("WeirdError", "something odd happened") == CLASS_UNKNOWN
        assert classify_step_failure("", None) == CLASS_UNKNOWN
        assert classify_step_failure("", "") == CLASS_UNKNOWN

    def test_never_raises(self):
        # non-string error text must not raise the classifier
        assert classify_step_failure("BusinessFailure", ["weird"]) == CLASS_UNKNOWN


class TestStepWiring:
    async def test_failed_step_carries_class(self):
        node = _FailNode(node_id="f1", config=None)
        node.config.label = "f1"
        node.config.params = {}
        wf = Workflow(name="fc-test")
        wf.add_node(node)
        eng = WorkflowEngine()
        execution = await eng.execute(wf)
        steps = execution.steps
        assert steps, "expected at least one step"
        assert steps[0].status == NodeStatus.FAILED
        assert steps[0].failure_class == CLASS_BUSINESS

    async def test_success_step_empty_class(self):
        class _OkNode(BaseNode):
            name = "ok_plain"

            async def execute(self, inputs):
                return NodeResult(status=NodeStatus.SUCCESS, data={"x": 1})

        ok = _OkNode(node_id="s1", config=None)
        ok.config.label = "s1"
        ok.config.params = {}
        wf = Workflow(name="fc-ok")
        wf.add_node(ok)
        eng = WorkflowEngine()
        execution = await eng.execute(wf)
        steps = execution.steps
        assert steps[0].status == NodeStatus.SUCCESS
        assert steps[0].failure_class == ""

    def test_step_dict_includes_class(self):
        from fusion_cowork.server.web_api import RunRegistry

        class _S:
            node_id = "n"
            node_name = "n"
            node_display_name = "n"

            class status:
                value = "failed"

            execution_time = 0.0
            summary = ""
            error = "e"
            output_data = {}
            input_data = {}
            tokens = None
            attempt = 1
            attempt_errors = []
            user_correction = False
            session_id = None
            json_repairs = 0
            failure_class = CLASS_MODEL

        d = RunRegistry._step_dict(_S())
        assert d["failure_class"] == CLASS_MODEL


class TestTelemetryPayload:
    async def test_node_finished_carries_class(self):
        from fusion_cowork.observability.ops_telemetry import OpsTelemetry

        captured = []

        class _Em:
            async def emit(self, event):
                captured.append(event)

        tel = OpsTelemetry(emitter=_Em())
        await tel.node_finished(
            "r1", "n1", "shell_exec", "failed", 10, failure_sig="s:Timeout", failure_class=CLASS_TIMEOUT
        )
        await tel.node_finished("r1", "n1", "shell_exec", "success", 5)
        assert captured[0]["payload"]["failure_class"] == CLASS_TIMEOUT
        assert "failure_class" not in captured[1]["payload"]

    def test_sig_still_raw(self):
        from fusion_cowork.observability.ops_telemetry import failure_signature

        assert failure_signature("shell_exec", "TimeoutError") == "shell_exec:TimeoutError"
