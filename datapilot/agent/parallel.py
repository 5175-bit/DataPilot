"""Validated plans and evidence from independent read-only analysis branches."""
from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any, Literal, TypedDict

from pydantic import BaseModel, ConfigDict, Field

from .evidence import usable
from .memory import truncate_observation
from .tools import TOOL_SPECS

MAX_BRANCHES = 4
MAX_BATCHES = 3
MAX_ATTEMPTS = 2
DISPATCH_TOOL = "dispatch_analysis"
SUPPLEMENT_TOOL = "collect_more_evidence"

AnalysisTool = Literal[
    "search_metric_dictionary", "run_governed_sql", "run_welch_ttest",
    "run_correlation_or_pareto", "run_data_quality_profile", "payment_bad_review_rates",
]


class AnalysisTask(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title: str = Field(min_length=2, max_length=80, description="简短的分析目标")
    tool: AnalysisTool = Field(description="必填工具名，与 title、arguments 同级")
    arguments: dict[str, Any] = Field(description="按所选工具原有参数 schema 填写，包括可直接执行的只读 SQL")


class DispatchPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tasks: list[AnalysisTask] = Field(min_length=2, max_length=MAX_BRANCHES)


class AdditionalPlan(DispatchPlan):
    tasks: list[AnalysisTask] = Field(min_length=1, max_length=MAX_BRANCHES)


class EvidenceTask(AnalysisTask):
    branch_id: str = Field(pattern=r"^A([1-9]|1[0-2])$", description="需要补充证据的已有分支编号")


class EvidencePlan(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    reason: str = Field(min_length=2, max_length=200, description="缺少什么证据，为什么要补查")
    tasks: list[EvidenceTask] = Field(min_length=1, max_length=MAX_BRANCHES)


def _schema(name: str, description: str, args: type[BaseModel]) -> dict[str, Any]:
    parameters = args.model_json_schema()
    # Supply the worker fields inline for providers that do not resolve nested $ref reliably.
    definitions = parameters.pop("$defs", {})
    items = parameters["properties"]["tasks"]["items"]
    if "$ref" in items:
        parameters["properties"]["tasks"]["items"] = definitions[items["$ref"].rsplit("/", 1)[1]]
    return {"type": "function", "function": {
        "name": name, "description": description, "parameters": parameters,
    }}


DISPATCH_SCHEMA = _schema(
    DISPATCH_TOOL,
    "一次提交 2 到 4 个互不依赖的只读分析任务。先用已有工具确认必要的字段和口径。"
    "每项用现有只读工具的参数格式。单独调用本工具，导出、落库和依赖前一步结果的操作不能放入并行批次。",
    DispatchPlan,
)
ADDITIONAL_SCHEMA = _schema(
    DISPATCH_TOOL, "为新问题新增 1 到 4 个只读分支，每项必须填写 title、tool、arguments。已有分支的缺口请用 collect_more_evidence。",
    AdditionalPlan,
)
SUPPLEMENT_SCHEMA = _schema(
    SUPPLEMENT_TOOL,
    "基于已经返回的证据，只为有具体证据缺口的分支提交不同的只读查询。"
    "按已有分支编号选择需要补查的分支，同一批每个分支至多一个任务。证据已足够时直接写总结。",
    EvidencePlan,
)


def tool_signature(name: str, arguments: dict[str, Any]) -> str:
    # Changing only the label of a read query does not provide additional evidence.
    if name == "run_governed_sql" and isinstance(arguments, dict) and isinstance(arguments.get("sql"), str):
        arguments = {"sql": arguments["sql"].strip().rstrip(";").strip()}
    return f"{name}:{json.dumps(arguments, sort_keys=True, ensure_ascii=False)}"


@dataclass(frozen=True)
class BranchJob:
    branch_id: str
    batch: int
    step: int
    title: str
    tool: str
    arguments: dict[str, Any]

    @classmethod
    def from_task(cls, task: AnalysisTask, branch_id: str, batch: int, step: int) -> BranchJob:
        schema = TOOL_SPECS[task.tool][1]
        arguments = schema.model_validate(task.arguments).model_dump(mode="json")
        return cls(branch_id, batch, step, task.title, task.tool, arguments)


class WorkerInput(TypedDict):
    job: BranchJob


class WorkerState(WorkerInput):
    attempts: list[dict[str, Any]]
    citations: dict[str, Any]
    chart: dict[str, Any]


@dataclass
class BranchOutcome:
    job: BranchJob
    attempts: list[dict[str, Any]]
    citations: dict[str, Any]
    chart: dict[str, Any]

    @property
    def result(self) -> dict[str, Any]:
        return self.attempts[-1]["result"]

    @property
    def has_evidence(self) -> bool:
        return usable(self.result)

    def observation(self) -> dict[str, Any]:
        return {
            "branch_id": self.job.branch_id,
            "title": self.job.title,
            "tool": self.job.tool,
            "has_evidence": self.has_evidence, "evidence_id": self.result.get("evidence_id"),
            "result": truncate_observation(self.result, max_chars=1800),
        }
