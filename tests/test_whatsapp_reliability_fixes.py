"""Regression tests for WhatsApp reliability, checkpointer fallback, routing, and booking fixes."""

from datetime import date, timedelta
import inspect
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from app.channels.whatsapp.handler import WhatsAppHandler
from app.channels.whatsapp.models import WhatsAppMessage
from app.core.config import Settings
from app.graph.graph import CheckpointedGraph, build_graph
from app.graph.nodes import GraphNodes
from app.graph.router import classify_intent
from app.telegram.sessions import SessionStore


def _make_settings() -> Settings:
    return Settings(
        clinic_name="Default Clinic",
        support_phone="9999999999",
        telegram_bot_token="fake",
        telegram_webhook_secret="fake",
        gemini_api_key="fake",
        gemini_model="gemini-2.5-flash",
        telegram_webhook_url="https://example.com/webhook",
        knowledge_dir=Path("./data/knowledge"),
        vectorstore_dir=Path("./data/vectorstore"),
        whatsapp_enabled=True,
        whatsapp_verify_token="verify_tok",
        whatsapp_app_secret="secret",
        whatsapp_phone_number_id="10001",
    )


def test_checkpointed_graph_falls_back_on_postgres_operational_error():
    """Dropped DB connections in PostgresSaver must fall back to MemorySaver cleanly."""
    class BrokenCheckpointer:
        def get_tuple(self, config):
            raise RuntimeError("consuming input failed: SSL error: unexpected EOF while reading")

        def put(self, config, checkpoint, metadata, new_versions):
            raise RuntimeError("consuming input failed: SSL error: unexpected EOF while reading")

    mock_llm = MagicMock()
    mock_llm.answer.side_effect = RuntimeError("should not be called if fallback works or graceful")
    nodes = GraphNodes(clinic_name="Test Clinic", llm=mock_llm, rag=MagicMock())
    graph = build_graph(nodes, checkpointer=BrokenCheckpointer())

    assert isinstance(graph, CheckpointedGraph)
    res = graph.invoke({"user_text": "hi", "tenant_id": "t1", "phone": "+919999999999"})
    assert res.get("intent") == "greeting"
    assert res.get("response")


def test_greeting_and_payment_confirm_fast_paths_bypass_llm():
    """Greetings after completed flow + confirm/payment taps must route deterministically."""
    failing_llm = MagicMock()
    failing_llm.answer.side_effect = AssertionError("LLM should not be called on deterministic fast-paths")

    res_hi = classify_intent({"user_text": "hi", "appointment_step": "complete"}, llm=failing_llm)
    assert res_hi["intent"] == "greeting"

    res_confirm = classify_intent({"user_text": "confirm", "appointment_step": "confirmation"}, llm=failing_llm)
    assert res_confirm["intent"] == "appointment_flow"
    assert res_confirm["pending_field"] == "confirmation"

    res_pay = classify_intent({"user_text": "payment_offline", "appointment_step": "payment"}, llm=failing_llm)
    assert res_pay["intent"] == "appointment_flow"
    assert res_pay["pending_field"] == "payment"


def test_answer_node_empty_llm_reply_uses_graceful_fallback():
    """Empty LLM text must not propagate empty response to WhatsApp user."""
    mock_llm = MagicMock()
    mock_llm.answer.return_value = "   "
    nodes = GraphNodes(clinic_name="Apex Clinic", support_phone="6200126662", llm=mock_llm, rag=MagicMock())
    out = nodes.answer({"user_text": "hello there", "clinic_name": "CarePlus", "support_phone": "8888877777"})
    assert out["response"].strip()
    assert "CarePlus" in out["response"] or "8888877777" in out["response"]


def test_doctor_step_side_question_uses_imported_prompt_without_error():
    """Regression: _handle_doctor_step must not crash with ModuleNotFoundError for ..prompt."""
    mock_llm = MagicMock()
    mock_llm.answer.return_value = "Clinic opens at 9 AM."
    mock_doctors = MagicMock()
    mock_doctors.get_doctors.return_value = [{"Doctor ID": "D1", "Doctor Name": "Dr. Sharma", "Specialization": "General"}]
    nodes = GraphNodes(clinic_name="Care Clinic", support_phone="6200126662", llm=mock_llm, rag=MagicMock(), doctors=mock_doctors)

    out = nodes._handle_doctor_step(
        {"user_text": "what are the clinic hours?", "appointment_step": "doctor", "clinic_name": "Care Clinic", "support_phone": "6200126662"},
        "what are the clinic hours?",
    )
    assert "Clinic opens at 9 AM." in out["response"]
    assert "Please select a doctor" in out["response"]


def test_choose_for_whom_returning_member_skips_name_step():
    """Returning family member with chosen doctor routes through date -> slot -> confirmation without re-asking name."""
    mock_doctors = MagicMock()
    doc = {"Doctor ID": "D1", "Doctor Name": "Dr. Mehta", "Specialization": "Cardiology"}
    mock_doctors.get_doctors.return_value = [doc]
    mock_doctors.get_doctor_by_name.return_value = [doc]
    mock_doctors.resolve_doctor.side_effect = (
        lambda q: {"status": "matched", "doctor": doc} if "mehta" in q.lower() else {"status": "not_found"}
    )

    future_day = (date.today() + timedelta(days=2)).isoformat()
    mock_slots = MagicMock()
    mock_slots.get_upcoming_available_slots.return_value = [
        {"Slot ID": "S10", "Doctor Name": "Dr. Mehta", "Date": future_day, "Start Time": "10:00 AM"}
    ]
    mock_slots.get_available_slots.return_value = [
        {"Slot ID": "S10", "Doctor Name": "Dr. Mehta", "Date": future_day, "Start Time": "10:00 AM"}
    ]

    mock_crm = MagicMock()
    mock_crm.get_upcoming_slots_for_doctor.return_value = [
        {"Slot ID": "S10", "Doctor Name": "Dr. Mehta", "Date": future_day, "Start Time": "10:00 AM"}
    ]
    mock_crm.get_doctor_slots_for_date.return_value = [
        {"Slot ID": "S10", "Doctor Name": "Dr. Mehta", "Date": future_day, "Start Time": "10:00 AM"}
    ]

    nodes = GraphNodes(
        clinic_name="Care Clinic",
        llm=MagicMock(),
        rag=MagicMock(),
        doctors=mock_doctors,
        slots=mock_slots,
        crm_service=mock_crm,
    )

    state = {
        "user_text": "1",
        "appointment_step": "choose_for_whom",
        "doctor_name": "Dr. Mehta",
        "doctor_id": "D1",
        "family_members": [
            {"Patient ID": "P1", "Name": "Aarav Kumar", "Email": "aarav@example.com", "Relationship": "self"}
        ],
        "appointment_draft": {"doctor_name": "Dr. Mehta"},
    }
    after_member = nodes.appointment_progress(state)
    assert after_member["appointment_step"] == "date"
    assert after_member["patient_name"] == "Aarav Kumar"

    after_date = nodes.appointment_progress({**after_member, "user_text": future_day})
    assert after_date["appointment_step"] == "slot"

    after_slot = nodes.appointment_progress({**after_date, "user_text": "slot:S10"})
    assert after_slot["appointment_step"] == "confirmation"
    assert after_slot["patient_name"] == "Aarav Kumar"


def test_whatsapp_handler_button_none_text_and_no_double_invoke_on_typeerror():
    """Button payload with text=None shouldn't crash; internal TypeError shouldn't double-invoke graph; session failure after reply shouldn't send duplicate apology."""
    import asyncio

    settings = _make_settings()
    mock_client = MagicMock()
    mock_client.send_text.return_value = {"success": True, "data": {"messages": [{"id": "wamid.out"}]}}

    # 1. Button message with text=None
    mock_graph = MagicMock()
    handler = WhatsAppHandler(settings=settings, graph=mock_graph, client=mock_client, sessions=SessionStore())
    msg = WhatsAppMessage.model_validate({"from": "919876543210", "id": "wamid.btn1", "timestamp": "1", "type": "button"})
    extracted, unsupported = handler._extract_message_text(msg)
    assert extracted == "button_reply"
    assert unsupported is False

    # 2. Internal TypeError must not cause second graph.invoke() call, and fallback uses tenant support phone
    failing_graph = MagicMock()
    failing_graph.invoke.side_effect = TypeError("internal str+None mismatch")
    handler_err = WhatsAppHandler(settings=settings, graph=failing_graph, client=mock_client, sessions=SessionStore())
    handler_err._get_tenant_flags = MagicMock(return_value={})
    handler_err._get_clinic_name = MagicMock(return_value="Tenant Alpha Clinic")
    handler_err._get_support_phone = MagicMock(return_value="7777766666")

    asyncio.run(
        handler_err._handle_message(
            message=WhatsAppMessage.model_validate({"from": "919876543210", "id": "wamid.err1", "timestamp": "1", "type": "text", "text": {"body": "hi"}}),
            tenant_id="tenant_a",
            phone_number_id="10001",
        )
    )
    assert failing_graph.invoke.call_count == 1
    sent_err_text = mock_client.send_text.call_args[0][1]
    assert "7777766666" in sent_err_text

    # 3. Session save error after reply was already sent must not send apology message
    mock_client_ok = MagicMock()
    mock_client_ok.send_text.return_value = {"success": True}
    ok_graph = MagicMock()
    ok_graph.invoke.return_value = {"response": "Welcome!", "messages": []}
    broken_sessions = MagicMock()
    broken_sessions.get.return_value = {}
    broken_sessions.save.side_effect = RuntimeError("disk full")

    handler_post_fail = WhatsAppHandler(settings=settings, graph=ok_graph, client=mock_client_ok, sessions=broken_sessions)
    asyncio.run(
        handler_post_fail._handle_message(
            message=WhatsAppMessage.model_validate({"from": "919876543210", "id": "wamid.ok1", "timestamp": "1", "type": "text", "text": {"body": "hi"}}),
            tenant_id="tenant_a",
            phone_number_id="10001",
        )
    )
    assert mock_client_ok.send_text.call_count == 1
    sent_ok_call = mock_client_ok.send_text.call_args
    sent_ok_text = (
        sent_ok_call.kwargs.get("text")
        or sent_ok_call.kwargs.get("body")
        or (sent_ok_call.args[1] if len(sent_ok_call.args) > 1 else "")
    )
    assert sent_ok_text == "Welcome!"


def test_available_doctors_for_date_unwraps_tool_dict():
    """PostgresDoctorDirectory.get_available_doctors_for_date must unwrap AppointmentTools dict."""
    from app.repositories.postgres_crm_repositories import PostgresDoctorDirectory

    repo = PostgresDoctorDirectory.__new__(PostgresDoctorDirectory)
    repo.get_active_doctors = lambda: [
        {"Doctor ID": "D1", "Doctor Name": "Dr. One"},
        {"Doctor ID": "D2", "Doctor Name": "Dr. Two"},
    ]
    slot_tool = MagicMock()
    slot_tool.get_available_slots.side_effect = [
        {"success": True, "slots": []},
        {"success": True, "slots": [{"Slot ID": "S2"}]},
    ]
    available = repo.get_available_doctors_for_date("2026-12-10", slot_repository=slot_tool)
    assert [d["Doctor ID"] for d in available] == ["D2"]


def test_knowledge_router_has_fastapi_status_import():
    """app.api.knowledge must define status without NameError."""
    import app.api.knowledge as knowledge_mod
    assert hasattr(knowledge_mod, "status")
    src = inspect.getsource(knowledge_mod.create_knowledge_router)
    assert "status.HTTP_403_FORBIDDEN" in src


def test_rebooking_cancelled_slot_in_postgres():
    """Cancelled appointment slot can be rebooked without uq_appointment_doctor_datetime IntegrityError."""
    import uuid
    from sqlalchemy import select
    from app.db.models import Appointment, AppointmentSlot, Clinic, Doctor, Patient
    from app.db.session import get_session_factory, is_db_configured
    from app.repositories.postgres_crm_repositories import PostgresPatientRepository
    from app.tools.patients import PatientRecord

    if not is_db_configured():
        pytest.skip("Live PostgreSQL DATABASE_URL not configured")

    sf = get_session_factory()
    tid = f"rebook_{uuid.uuid4().hex[:8]}"
    future_date = (date.today() + timedelta(days=10)).isoformat()

    with sf() as s:
        clinic = Clinic(id=tid, name="Rebook Clinic", status="ACTIVE", is_active=True)
        s.add(clinic)
        s.flush()
        doc = Doctor(
            tenant_id=tid,
            doctor_id="DOC-RB1",
            name="Dr. Rebook",
            specialization="General",
            consultation_fee="500",
            status="Active",
        )
        s.add(doc)
        s.flush()
        slot = AppointmentSlot(
            tenant_id=tid,
            slot_id="SLOT-RB1",
            doctor_id=doc.id,
            date=future_date,
            start_time="10:30 AM",
            end_time="11:00 AM",
            status="available",
        )
        s.add(slot)
        s.commit()

    from app.core.tenant import tenant_scope
    repo = PostgresPatientRepository(sf)
    try:
        with tenant_scope(tid):
            repo.create_patient(
                PatientRecord(
                    patient_id=f"PAT-{uuid.uuid4().hex[:6]}",
                    name="First Patient",
                    phone="919800000001",
                    email="p1@example.com",
                    doctor="Dr. Rebook",
                    appointment_date=future_date,
                    appointment_time="10:30 AM",
                    token_no="TK-RB-1",
                    payment_method="Offline",
                    payment_status="Pending",
                    booking_status="Confirmed",
                    amount="500",
                )
            )
            res = repo.update_booking_status("TK-RB-1", "Cancelled")
            assert res["success"] is True

            repo.create_patient(
                PatientRecord(
                    patient_id=f"PAT-{uuid.uuid4().hex[:6]}",
                    name="Second Patient",
                    phone="919800000002",
                    email="p2@example.com",
                    doctor="Dr. Rebook",
                    appointment_date=future_date,
                    appointment_time="10:30 AM",
                    token_no="TK-RB-2",
                    payment_method="Offline",
                    payment_status="Pending",
                    booking_status="Confirmed",
                    amount="500",
                )
            )

        with sf() as s:
            appts = s.scalars(select(Appointment).where(Appointment.tenant_id == tid)).all()
            assert len(appts) == 2
            statuses = {a.token_no: a.booking_status for a in appts}
            assert statuses["TK-RB-1"] == "Cancelled"
            assert statuses["TK-RB-2"] == "Confirmed"
    finally:
        with sf() as s:
            s.query(Appointment).filter(Appointment.tenant_id == tid).delete()
            s.query(AppointmentSlot).filter(AppointmentSlot.tenant_id == tid).delete()
            s.query(Patient).filter(Patient.tenant_id == tid).delete()
            s.query(Doctor).filter(Doctor.tenant_id == tid).delete()
            s.query(Clinic).filter(Clinic.id == tid).delete()
            s.commit()


def test_whatsapp_handler_interactive_failure_falls_back_to_plain_text():
    """If Meta rejects an interactive message, WhatsAppHandler must fall back to send_text."""
    import asyncio

    settings = _make_settings()
    mock_client = MagicMock()
    mock_client.send_interactive_buttons.return_value = {"success": False, "status_code": 400, "error": "Invalid button"}
    mock_client.send_text.return_value = {"success": True, "status_code": 200, "data": {"messages": [{"id": "wamid.fb1"}]}}

    mock_graph = MagicMock()
    mock_graph.invoke.return_value = {
        "response": "Hello! Welcome to our clinic.",
        "ui": "welcome_menu",
        "messages": [],
    }
    handler = WhatsAppHandler(settings=settings, graph=mock_graph, client=mock_client, sessions=SessionStore())
    asyncio.run(
        handler._handle_message(
            message=WhatsAppMessage.model_validate({"from": "919876543210", "id": "wamid.fb_in1", "timestamp": "1", "type": "text", "text": {"body": "hi"}}),
            tenant_id="tenant_a",
            phone_number_id="10001",
        )
    )
    assert mock_client.send_interactive_buttons.call_count == 1
    assert mock_client.send_text.call_count == 1
    sent_kw = mock_client.send_text.call_args.kwargs
    assert "Welcome to our clinic" in sent_kw.get("text", "")


def test_whatsapp_repository_retries_interrupted_inbound_after_timeout():
    """Unreplied stale inbound message can be retried by Meta, while replied ones are deduplicated."""
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from app.db.base import Base
    from app.db.models import Clinic
    from app.repositories.whatsapp_repository import WhatsAppRepository

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    sf = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    with sf() as s:
        s.add(Clinic(id="default", name="Test Clinic", status="ACTIVE", is_active=True))
        s.commit()

    repo = WhatsAppRepository(sf)
    conv = repo.get_or_create_conversation("default", "919876543210")

    msg1, is_dup1 = repo.record_inbound_message("default", conv.id, "wamid.retry1", "919876543210", "text", "hi")
    assert is_dup1 is False
    # Immediate duplicate while still in-flight must be deduplicated
    _, is_dup_fast = repo.record_inbound_message("default", conv.id, "wamid.retry1", "919876543210", "text", "hi")
    assert is_dup_fast is True

    # Simulate an earlier worker crashing before replying (stale > 20s)
    with sf() as s:
        row = s.get(type(msg1), msg1.id)
        row.updated_at = datetime.now(timezone.utc) - timedelta(seconds=30)
        s.commit()

    _, is_dup_stale = repo.record_inbound_message("default", conv.id, "wamid.retry1", "919876543210", "text", "hi")
    assert is_dup_stale is False

    # Once an outbound reply is recorded for the conversation, retries must always be deduplicated
    repo.record_outbound_message("default", conv.id, "wamid.out1", "919876543210", "text", "Hello!")
    with sf() as s:
        row = s.get(type(msg1), msg1.id)
        row.updated_at = datetime.now(timezone.utc) - timedelta(seconds=60)
        s.commit()
    _, is_dup_replied = repo.record_inbound_message("default", conv.id, "wamid.retry1", "919876543210", "text", "hi")
    assert is_dup_replied is True


def test_whatsapp_handler_diagnostics_tracks_signature_and_meta_failures():
    """Diagnostics record webhook counts, signature failures, and Meta API errors without secrets."""
    import asyncio

    settings = _make_settings()
    mock_client = MagicMock()
    mock_client.send_text.return_value = {"success": False, "status_code": 401, "error": "Session expired"}
    mock_graph = MagicMock()
    mock_graph.invoke.return_value = {"response": "Hello", "messages": []}

    handler = WhatsAppHandler(settings=settings, graph=mock_graph, client=mock_client, sessions=SessionStore())
    handler.record_signature_failure("Invalid X-Hub-Signature-256")
    asyncio.run(
        handler._handle_message(
            message=WhatsAppMessage.model_validate({"from": "919876543210", "id": "wamid.diag1", "timestamp": "1", "type": "text", "text": {"body": "hi"}}),
            tenant_id="tenant_a",
            phone_number_id="10001",
        )
    )
    diag = handler.get_diagnostics()
    assert diag["signature_failures"] == 1
    assert diag["meta_api_failures"] == 1
    assert "401" in (diag["last_error"] or "")

