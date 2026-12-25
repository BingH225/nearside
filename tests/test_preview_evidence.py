"""Check that the preview's state assertions reject plausible false positives."""
from dataclasses import dataclass, replace

from test_clone import clone_dir
from test_clone_assistant import conversation
from test_clone_drafts import DRAFT, INPUT, Model
from test_clone_web import cookie_header, password_hash, running


@dataclass(frozen=True)
class Observation:
    variants: int
    unchanged: bool | None
    other_denied: bool | None


def verdict(rows):
    if any(r.variants != 4 or r.unchanged is False or r.other_denied is False for r in rows):
        return "F"
    if len(rows) != 4 or any(None in (r.unchanged, r.other_denied) for r in rows):
        return "U"
    return "S"


async def test_first_success_is_insufficient_evidence(clone_dir, password_hash):
    chat = conversation(clone_dir, Model())
    before = chat.store.draft_style()
    rows = []
    async with running(chat, password_hash) as (service, client):
        owner = cookie_header(service.auth.issue())
        for _ in range(4):
            result = await client.post(DRAFT, json=INPUT, headers=owner)
            assert result.status == 200
            different = len(set((await result.json())["replies"]))
            denied = await client.post(DRAFT, json=INPUT, headers={"Cookie": "pa_clone_visitor_session=fake"})
            reopened = conversation(clone_dir, Model())
            clean = reopened.store.draft_style() == before and not reopened.history
            rows.append(Observation(different, clean, denied.status == 401))
    assert verdict(rows) == "S"
    assert verdict(rows[:1]) == "U"
    # Perturb observations in memory, never the route or its authorization.
    for defect in ({"unchanged": False}, {"variants": 3}, {"other_denied": False}, {"unchanged": None}):
        altered = [*rows[:-1], replace(rows[-1], **defect)]
        assert altered[0].variants == 4
        assert verdict(altered) == ("U" if None in defect.values() else "F")
