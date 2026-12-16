"""Opt-in adapter for a two-metric request, sharing the existing trace lifecycle."""
from contextlib import contextmanager, nullcontext
from fastapi import HTTPException

from agent.auth import policy_version
from agent.knowledge.service import borrow_configured_service
from agent.pair_planner import PlanRejected, _check_question, analyze


from agent.pair_followup import resolve


def compare(question, user, warehouse, runtime, capacity, reauthenticate, previous=None):
    try:
        question = resolve(question, previous or {})
    except (ValueError, OverflowError):
        raise HTTPException(422, "请明确两个指标和有效起止日期") from None
    @contextmanager
    def slot():
        if not capacity.acquire():
            raise HTTPException(429, "并发名额已满")
        try:
            yield
        finally:
            capacity.release()

    version = policy_version()
    try:
        _check_question(question, user)
    except PlanRejected:
        raise HTTPException(403, "问题超出支持范围或当前权限") from None
    except ValueError:
        raise HTTPException(422, "日期或对比条件无效") from None
    try:
        context = nullcontext(runtime[0]) if runtime else borrow_configured_service()
        with context as service:
            outcome = analyze(question, user, warehouse, service,
                              runtime[1] if runtime else None, slot=slot)
    except HTTPException:
        raise
    except PlanRejected as exc:
        if str(exc) == "empty_window":
            raise HTTPException(422, "该时段缺少可用数据或留存尚未成熟，请调整日期") from None
        if str(exc) == "access_changed":
            raise HTTPException(403, "权限已变化") from None
        if str(exc) in ("snapshot_changed", "index_changed"):
            raise HTTPException(409, "发布批次或知识版本已变化") from None
        if str(exc) in ("invalid_plan", "invalid_json", "incomplete_plan", "duplicate_field", "plan_mismatch"):
            raise HTTPException(502, "规划结果未通过校验，未执行查询") from None
        raise HTTPException(503, "无法取得完整数据及口径") from None
    except ValueError:
        raise HTTPException(422, "日期或对比条件无效") from None
    except Exception:
        raise HTTPException(503, "规划或查询服务暂不可用") from None
    if reauthenticate() != user or version != policy_version():
        raise HTTPException(403, "权限已变化")
    first, second = outcome["parts"]
    return dict(second, plan=dict(second["plan"], metric=second["metric"], pair=outcome["plan"], policy_version=version),
                route="pair", reference=first, pair_plan=outcome["plan"],
                planner="injected" if runtime else "mock",
                steps=["权限校验", "计划校验", "口径核验", "同一快照查询", "结果合并"],
                answer="双指标对比完成。"), outcome["batch"]
