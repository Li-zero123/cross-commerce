"""RBAC 权限控制（FR-036）。

- planner：run + resume + read；
- buyer：run + read；
- viewer：只读；
- approver：read + approve + reject（审批角色与执行角色分离：只有审批角色可批准/驳回，且审批人必须仍在审批链内）。

越权抛 PermissionDeniedError。
"""
from __future__ import annotations

from enum import Enum

from src.domain.errors import PermissionDeniedError


class Role(str, Enum):
    PLANNER = "planner"
    BUYER = "buyer"
    VIEWER = "viewer"
    APPROVER = "approver"


class Operation(str, Enum):
    RUN = "run"
    RESUME = "resume"
    READ = "read"
    APPROVE = "approve"
    REJECT = "reject"


ROLE_PERMISSIONS: dict[Role, frozenset[Operation]] = {
    Role.PLANNER: frozenset({Operation.RUN, Operation.RESUME, Operation.READ}),
    Role.BUYER: frozenset({Operation.RUN, Operation.READ}),
    Role.VIEWER: frozenset({Operation.READ}),
    Role.APPROVER: frozenset({Operation.READ, Operation.APPROVE, Operation.REJECT}),
}


def _coerce(role: Role | str) -> Role:
    if isinstance(role, Role):
        return role
    try:
        return Role(str(role))
    except ValueError as exc:
        raise PermissionDeniedError(
            f"未知角色: {role!r}（允许：planner / buyer / viewer / approver）"
        ) from exc


def _coerce_op(operation: Operation | str) -> Operation:
    if isinstance(operation, Operation):
        return operation
    try:
        return Operation(str(operation))
    except ValueError as exc:
        raise PermissionDeniedError(f"未知操作: {operation!r}") from exc


def allowed_operations(role: Role | str) -> frozenset[Operation]:
    return ROLE_PERMISSIONS[_coerce(role)]


def can(role: Role | str, operation: Operation | str) -> bool:
    try:
        return _coerce_op(operation) in allowed_operations(role)
    except PermissionDeniedError:
        return False


def require_permission(role: Role | str, operation: Operation | str) -> None:
    resolved = _coerce(role)
    op = _coerce_op(operation)
    if op not in ROLE_PERMISSIONS[resolved]:
        raise PermissionDeniedError(
            f"PermissionDenied：角色 {resolved.value} 无权执行 {op.value}（允许：{sorted(o.value for o in ROLE_PERMISSIONS[resolved])}）"
        )
