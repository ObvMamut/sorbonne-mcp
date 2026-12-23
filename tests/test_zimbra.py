from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from sorbonne_mcp.soap import ZimbraError
from sorbonne_mcp.zimbra import Draft
from tests.zcs import MAIL, USER, Zcs

ALIAS = "sam.example@school.example"


async def test_folders_come_with_their_paths_and_unread_counts() -> None:
    folders = await Zcs().client().folders()
    assert [(f.path, f.unread) for f in folders if f.kind == "message"] == [
        ("/Inbox", 3),
        ("/Sent", 0),
        ("/Cours", 0),
        ("/Cours/L1", 0),
    ]


async def test_search_passes_the_query_on_and_reads_the_summary() -> None:
    server = Zcs(Search={"m": [MAIL], "more": True})
    found, more = await server.client().search("from:prof is:unread", 20, 40)
    sent = server.last("Search")
    assert sent["query"] == {"_content": "from:prof is:unread"}
    assert (sent["types"], sent["limit"], sent["offset"]) == ("message", 20, 40)
    assert more is True
    (mail,) = found
    assert (mail.id, mail.subject, mail.unread) == ("4221", "Oral exam", True)
    assert [a.email for a in mail.sender] == ["prof@school.example"]
    assert mail.date == datetime.fromtimestamp(1797925715, UTC)


async def test_message_text_and_attachments() -> None:
    server = Zcs(GetMsg={"m": [MAIL]})
    mail = await server.client().message("4221")
    assert "read" not in server.last("GetMsg")["m"]  # reading must not mark it as read
    assert mail.text == "Monday at 10."
    assert [(a.part, a.name, a.size) for a in mail.attachments] == [("2", "plan.pdf", 8)]
    assert mail.message_id == "<m1@school.example>" and mail.is_invitation is False


async def test_a_message_with_only_html_becomes_text() -> None:
    html = {"part": "1", "ct": "text/html", "body": True, "content": "<p>Hi <b>you</b></p>"}
    server = Zcs(GetMsg={"m": [{**MAIL, "mp": [html], "inv": [{"comp": []}]}]})
    mail = await server.client().message("4221")
    assert mail.text == "Hi you" and mail.attachments == () and mail.is_invitation is True


@pytest.mark.parametrize("bad", ["", "1,2", "a b", "../1", "1" * 100])
async def test_an_odd_id_sends_nothing(bad: str) -> None:
    server = Zcs()
    with pytest.raises(ZimbraError, match="id"):
        await server.client().message(bad)
    with pytest.raises(ZimbraError, match="id"):
        await server.client().act(["4221", bad], "delete")
    assert server.requests == []


async def test_send() -> None:
    server = Zcs(SendMsg={"m": [{"id": "9"}]})
    draft = Draft(
        to=["Prof Exemple <prof@school.example>"],
        cc=["b@school.example"],
        bcc=["c@school.example"],
        subject="Hello",
        body="Dear <prof>,",
        files=[("a.pdf", b"1"), ("b.pdf", b"2")],
    )
    await server.client().send(draft)
    assert server.last("SendMsg")["m"] == {
        "e": [
            {"t": "t", "a": "prof@school.example", "p": "Prof Exemple"},
            {"t": "c", "a": "b@school.example"},
            {"t": "b", "a": "c@school.example"},
        ],
        "su": {"_content": "Hello"},
        "mp": [{"ct": "text/plain", "content": {"_content": "Dear <prof>,"}}],
        "attach": {"aid": "aid-1,aid-2"},
    }


@pytest.mark.parametrize("address", ["", "prof", "a@b\r\nBcc: x@y.z", "a@b.c, d@e.f", "@x.y"])
async def test_a_bad_address_sends_nothing(address: str) -> None:
    server = Zcs()
    with pytest.raises(ZimbraError, match="address"):
        await server.client().send(Draft(to=[address], subject="s", body="b"))
    assert server.requests == []


async def test_a_mail_needs_a_recipient() -> None:
    with pytest.raises(ZimbraError, match="recipient"):
        await Zcs().client().send(Draft(to=[], subject="s", body="b"))


async def test_reply_goes_to_the_sender_and_keeps_the_thread() -> None:
    server = Zcs(GetMsg={"m": [MAIL]}, SendMsg={"m": [{"id": "9"}]})
    recipients = await server.client().reply("4221", "Thanks!", everyone=False, files=[])
    sent = server.last("SendMsg")["m"]
    assert recipients == ["prof@school.example"]
    assert [(e["t"], e["a"]) for e in sent["e"]] == [("t", "prof@school.example")]
    assert (sent["origid"], sent["rt"]) == ("4221", "r")
    assert sent["irt"] == {"_content": "<m1@school.example>"}
    assert sent["su"] == {"_content": "Re: Oral exam"}
    text = sent["mp"][0]["content"]["_content"]
    assert text.startswith("Thanks!\n\n") and "> Monday at 10." in text


async def test_reply_all_leaves_the_user_out_and_obeys_reply_to() -> None:
    mail = {**MAIL, "su": "RE: x", "e": [*MAIL["e"], {"t": "r", "a": "list@school.example"}]}
    server = Zcs(GetMsg={"m": [mail]}, SendMsg={"m": [{"id": "9"}]})
    await server.client().reply("4221", "ok", everyone=True, files=[])
    sent = server.last("SendMsg")["m"]
    assert [(e["t"], e["a"]) for e in sent["e"]] == [
        ("t", "list@school.example"),
        ("t", "peer@school.example"),
        ("c", "office@school.example"),
    ]
    assert USER not in str(sent["e"]) and sent["su"] == {"_content": "RE: x"}


async def test_a_sender_name_with_a_comma_can_be_answered() -> None:
    mail = {**MAIL, "e": [{"t": "f", "a": "jd@school.example", "p": "DUPONT, Jean"}]}
    server = Zcs(GetMsg={"m": [mail]}, SendMsg={"m": [{"id": "9"}]})
    await server.client().reply("4221", "ok", everyone=False, files=[])
    assert server.last("SendMsg")["m"]["e"] == [
        {"t": "t", "a": "jd@school.example", "p": "DUPONT, Jean"}
    ]


@pytest.mark.parametrize("aliases", ["Sam.Example@school.example", ["x@y.example", ALIAS]])
async def test_the_users_other_addresses_are_the_user_too(aliases: object) -> None:
    people = [{"t": "f", "a": "prof@school.example"}, {"t": "t", "a": ALIAS}]
    mine = [{"t": "f", "a": ALIAS}, {"t": "t", "a": "prof@school.example"}]
    server = Zcs(
        GetInfo={"name": USER, "attrs": {"_attrs": {"zimbraMailAlias": aliases}}},
        GetMsg=[{"m": [{**MAIL, "e": people}]}, {"m": [{**MAIL, "e": mine}]}],
        SendMsg={"m": [{"id": "9"}]},
    )
    client = server.client()
    for _ in range(2):
        reached = await client.reply("4221", "ok", everyone=True, files=[])
        assert reached == ["prof@school.example"]
    assert [name for name, _ in server.sent].count("GetInfo") == 1


async def test_a_note_to_oneself_can_be_answered() -> None:
    mail = {**MAIL, "e": [{"t": "f", "a": USER}, {"t": "t", "a": USER}]}
    server = Zcs(GetMsg={"m": [mail]}, SendMsg={"m": [{"id": "9"}]})
    assert await server.client().reply("4221", "ok", everyone=False, files=[]) == [USER]


async def test_replying_to_a_mail_the_user_sent_goes_to_its_recipients() -> None:
    mine = {**MAIL, "e": [{"t": "f", "a": USER}, {"t": "t", "a": "prof@school.example"}]}
    server = Zcs(GetMsg={"m": [mine]}, SendMsg={"m": [{"id": "9"}]})
    assert await server.client().reply("4221", "ps", everyone=False, files=[]) == [
        "prof@school.example"
    ]


async def test_forward_carries_the_text_and_the_attachments() -> None:
    server = Zcs(GetMsg={"m": [MAIL]}, SendMsg={"m": [{"id": "9"}]})
    await server.client().forward("4221", ["peer@school.example"], "FYI")
    sent = server.last("SendMsg")["m"]
    assert (sent["origid"], sent["rt"]) == ("4221", "w")
    assert sent["attach"] == {"mp": [{"mid": "4221", "part": "2"}]}
    assert sent["su"] == {"_content": "Fwd: Oral exam"} and "irt" not in sent
    assert "Monday at 10." in sent["mp"][0]["content"]["_content"]


async def test_drafts_are_saved_replaced_and_sent() -> None:
    server = Zcs(SaveDraft={"m": [{"id": "77"}]}, SendMsg={"m": [{"id": "9"}]})
    client = server.client()
    draft = Draft(to=[], subject="s", body="b")  # a draft may have no recipient yet
    assert await client.save_draft(draft) == "77"
    assert "id" not in server.last("SaveDraft")["m"]
    assert await client.save_draft(draft, "77") == "77"
    assert server.last("SaveDraft")["m"]["id"] == "77"


@pytest.mark.parametrize(
    ("action", "op"),
    [
        ("read", "read"),
        ("unread", "!read"),
        ("flag", "flag"),
        ("unflag", "!flag"),
        ("trash", "trash"),
        ("delete", "delete"),
    ],
)
async def test_actions(action: str, op: str) -> None:
    server = Zcs(MsgAction={"action": {"id": "1,2", "op": op}})
    await server.client().act(["1", "2"], action)
    assert server.last("MsgAction") == {"action": {"id": "1,2", "op": op}}


async def test_move_takes_a_folder_path() -> None:
    server = Zcs(MsgAction={"action": {"id": "1", "op": "move"}})
    await server.client().act(["1"], "move", "cours/l1")
    assert server.last("MsgAction") == {"action": {"id": "1", "op": "move", "l": "301"}}
    with pytest.raises(ZimbraError, match="folder"):
        await server.client().act(["1"], "move", "Nowhere")
    with pytest.raises(ZimbraError, match="action"):
        await server.client().act(["1"], "explode")


WEEKLY = {
    "id": "50",
    "invId": "50-49",
    "name": "Analysis",
    "loc": "Room 12",
    "recur": True,
    "isOrg": True,
    "dur": 7200000,
    "ptst": "AC",
    "inst": [
        {"s": 1798106400000, "ridZ": "20261224T100000Z", "tzo": 3600000},
        {"s": 1798711200000, "ex": True, "loc": "Room 14", "invId": "50-55", "tzo": 3600000},
    ],
}
HOLIDAY = {
    "id": "60",
    "invId": "60-59",
    "name": "Holiday",
    "allDay": True,
    "dur": 86400000,
    "inst": [{"s": 1798066800000, "tzo": 3600000}],
}
BEGIN, END = datetime(2026, 12, 23, tzinfo=UTC), datetime(2027, 1, 6, tzinfo=UTC)


async def test_every_occurrence_of_every_calendar() -> None:
    server = Zcs(Search={"appt": [WEEKLY, HOLIDAY]})
    holiday, first, second = await server.client().events(BEGIN, END)
    sent = server.last("Search")
    assert sent["types"] == "appointment"
    assert sent["query"] == {"_content": 'inid:"10" or inid:"400"'}
    assert sent["calExpandInstStart"] == int(BEGIN.timestamp() * 1000)
    assert (holiday.start, holiday.end) == (date(2026, 12, 24), date(2026, 12, 24))
    assert first.start == datetime(2026, 12, 24, 10, 0, tzinfo=UTC)
    assert first.end == datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    assert (first.id, first.location, first.recurring) == ("50-49", "Room 12", True)
    assert (second.id, second.location) == ("50-55", "Room 14")


async def test_create_event() -> None:
    server = Zcs(CreateAppointment={"invId": "70-69"})
    created = await server.client().create_event(
        title="Oral",
        start=datetime(2027, 1, 5, 9, 0, tzinfo=UTC),
        end=datetime(2027, 1, 5, 10, 0, tzinfo=UTC),
        location="B1",
        description="Bring ID",
        attendees=["peer@school.example"],
        repeat="weekly",
        until=date(2027, 2, 1),
    )
    assert created == "70-69"
    m = server.last("CreateAppointment")["m"]
    (comp,) = m["inv"]["comp"]
    assert comp["s"] == [{"d": "20270105T100000", "tz": "Europe/Paris"}]
    assert comp["e"] == [{"d": "20270105T110000", "tz": "Europe/Paris"}]
    assert (comp["name"], comp["loc"], comp["allDay"]) == ("Oral", "B1", "0")
    assert comp["or"] == {"a": USER}
    assert [a["a"] for a in comp["at"]] == ["peer@school.example"]
    rule = comp["recur"][0]["add"][0]["rule"][0]
    assert rule["freq"] == "WEE" and rule["until"] == [{"d": "20270201"}]
    assert m["e"] == [{"t": "t", "a": "peer@school.example"}]
    assert m["mp"][0]["content"]["_content"] == "Bring ID"


async def test_create_an_all_day_event() -> None:
    server = Zcs(CreateAppointment={"invId": "70-69"})
    await server.client().create_event(
        title="Holiday", start=date(2027, 1, 5), end=date(2027, 1, 6)
    )
    (comp,) = server.last("CreateAppointment")["m"]["inv"]["comp"]
    assert comp["allDay"] == "1" and comp["s"] == [{"d": "20270105"}]
    assert comp["e"] == [{"d": "20270106"}] and "recur" not in comp and "at" not in comp


@pytest.mark.parametrize(
    ("start", "end"),
    [
        (datetime(2027, 1, 5, 10, tzinfo=UTC), datetime(2027, 1, 5, 9, tzinfo=UTC)),
        (date(2027, 1, 5), datetime(2027, 1, 5, 9, tzinfo=UTC)),
    ],
)
async def test_an_event_must_end_after_it_starts(start: datetime, end: datetime) -> None:
    server = Zcs()
    with pytest.raises(ZimbraError, match="end"):
        await server.client().create_event(title="x", start=start, end=end)
    assert server.requests == []


STORED = {
    "appt": [
        {
            "id": "50",
            "ms": 11,
            "rev": 12,
            "inv": [
                {
                    "id": 49,
                    "comp": [
                        {
                            "name": "Analysis",
                            "loc": "Room 12",
                            "allDay": False,
                            "s": [{"d": "20261224T110000", "tz": "Europe/Paris", "u": 1}],
                            "e": [{"d": "20261224T130000", "tz": "Europe/Paris", "u": 2}],
                            "or": {"a": USER, "url": USER},
                            "at": [{"a": "peer@school.example", "ptst": "AC", "url": "x"}],
                            "recur": [{"add": [{"rule": [{"freq": "WEE"}]}]}],
                            "desc": [{"_content": "Old notes"}],
                            "isOrg": True,
                            "calItemId": "50",
                        }
                    ],
                }
            ],
        }
    ]
}


async def test_edit_changes_only_what_was_given() -> None:
    server = Zcs(GetAppointment=STORED, ModifyAppointment={"invId": "50-60"})
    assert await server.client().edit_event("50-49", location="Room 20") == "50-60"
    assert server.last("GetAppointment")["id"] == "50"
    sent = server.last("ModifyAppointment")
    assert (sent["id"], sent["comp"], sent["ms"], sent["rev"]) == ("50-49", 0, 11, 12)
    (comp,) = sent["m"]["inv"]["comp"]
    assert comp["loc"] == "Room 20" and comp["name"] == "Analysis"
    assert comp["s"] == [{"d": "20261224T110000", "tz": "Europe/Paris"}]
    assert comp["recur"] == STORED["appt"][0]["inv"][0]["comp"][0]["recur"]  # type: ignore[index]
    assert [a["a"] for a in comp["at"]] == ["peer@school.example"]
    assert sent["m"]["e"] == [{"t": "t", "a": "peer@school.example"}]
    assert sent["m"]["mp"][0]["content"]["_content"] == "Old notes"


async def test_moving_only_the_start_keeps_the_length() -> None:
    server = Zcs(GetAppointment=STORED, ModifyAppointment={"invId": "50-60"})
    await server.client().edit_event("50-49", start=datetime(2026, 12, 24, 14, 0, tzinfo=UTC))
    (comp,) = server.last("ModifyAppointment")["m"]["inv"]["comp"]
    assert comp["s"] == [{"d": "20261224T150000", "tz": "Europe/Paris"}]
    assert comp["e"] == [{"d": "20261224T170000", "tz": "Europe/Paris"}]


async def test_cancel_tells_the_attendees() -> None:
    server = Zcs(GetAppointment=STORED, CancelAppointment={})
    await server.client().cancel_event("50-49")
    sent = server.last("CancelAppointment")
    assert (sent["id"], sent["comp"]) == ("50-49", 0) and "inst" not in sent
    assert sent["m"]["e"] == [{"t": "t", "a": "peer@school.example"}]
    await server.client().cancel_event("50-49", datetime(2026, 12, 31, 10, 0, tzinfo=UTC))
    assert server.last("CancelAppointment")["inst"] == {
        "d": "20261231T110000",
        "tz": "Europe/Paris",
    }


async def test_answer_an_invitation() -> None:
    server = Zcs(SendInviteReply={"status": "OK"})
    await server.client().answer_invitation("4221", "accept")
    assert server.last("SendInviteReply") == {
        "id": "4221",
        "compNum": 0,
        "verb": "ACCEPT",
        "updateOrganizer": "1",
    }
    with pytest.raises(ZimbraError, match="answer"):
        await server.client().answer_invitation("4221", "maybe")
