"""Match gate buttons for the same physical dial destination across branches."""
from link_manager import normalize_phone
import re


def _dial_number(value):
    normalized=normalize_phone(value)
    if normalized:
        return normalized
    digits=str(value).removeprefix('+')
    return '+'+digits if re.fullmatch(r'[0-9]{3,6}',digits) else None


def physical_gate_phone(gate):
    return _dial_number(gate.phone) if gate.type == 'gate' else None


def physical_gate_routes(branches, phone, *, include_disabled=False):
    target = _dial_number(phone)
    if not target:
        return []
    routes = [(branch, gate) for branch in branches.get_all_branches() if branch.enabled or include_disabled
              for gate in branch.buttons if physical_gate_phone(gate) == target]
    return sorted(routes, key=lambda route: (route[0].name.casefold(), route[0].branch_id, route[1].stable_id))
