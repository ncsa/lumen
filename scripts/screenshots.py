#!/usr/bin/env python
"""Regenerate the help-doc screenshots in docs/img/ from a running dev instance.

Captures Chat, Models, Usage, Projects, Project detail, Profile, Model detail and the
admin Audit log with the
footer and skip-to-content link cropped out. The chat shot opens a seeded conversation so
the copy buttons show; the model-detail shot is taken as a non-admin user so
admin-only endpoint URLs are not exposed.

Prerequisites (see scripts/README.md):
  - `uv run dummy` (echo backend) running, or real model backends reachable
  - the app running with a dev config that sets `app.dev_user` (an admin):
        CONFIG_YAML=./dev.config.yaml uv run python -c \
          "from lumen import create_app; create_app().run(port=5001, debug=True, threaded=True)"
  - `uv run python -m playwright install chromium`

Then, with the SAME CONFIG_YAML:
    CONFIG_YAML=./dev.config.yaml uv run python scripts/screenshots.py

Env vars: BASE_URL (default http://localhost:5001), OUTPUT_DIR (default docs/img),
MODEL (default: first active model), CHROME_PATH (fallback browser executable).
"""
import os
from datetime import timedelta
from decimal import Decimal

from playwright.sync_api import sync_playwright
from sqlalchemy import select

from lumen import create_app
from lumen.blueprints.profile.routes import key_secret_fields
from lumen.extensions import db
from lumen.models.api_key import KEY_TYPE_MONITORING, KEY_TYPE_NORMAL, APIKey
from lumen.models.audit_log import AuditLog
from lumen.models.entity import Entity
from lumen.models.entity_manager import EntityManager
from lumen.models.group import Group
from lumen.models.model_config import ModelConfig
from lumen.services.audit import ERASED_USER_TOKEN, group_ref, project_ref, record_audit, user_ref
from lumen.services.crypto import hash_api_key
from lumen.timeutils import utcnow

BASE = os.environ.get("BASE_URL", "http://localhost:5001").rstrip("/")
OUT = os.environ.get("OUTPUT_DIR", "docs/img")
DEMO_USER = "screenshot-demo@example.com"
DEMO_MANAGER = "screenshot-manager@example.com"
DEMO_NOTICE = "Responses may be logged for quality review."

HIDE_CSS = """
ilw-footer, footer, [slot='footer'] { display:none !important; }
"""


def ensure_demo_data(app):
    """Idempotently create a non-admin demo user (for the URL-free model-detail
    shot) and a demo project with a key, then return (model_name, user_cookie)."""
    with app.app_context():
        model = os.environ.get("MODEL")
        if not model:
            mc = db.session.execute(
                select(ModelConfig).where(ModelConfig.active).order_by(ModelConfig.model_name)
            ).scalars().first()
            model = mc.model_name if mc else ""

        # A plain notice (no acknowledgement) so model-detail.png shows the
        # left-column Notice block. Set after create_app()'s config sync.
        captured = db.session.execute(
            select(ModelConfig).filter_by(model_name=model)
        ).scalar_one_or_none()
        if captured:
            captured.notice = DEMO_NOTICE

        user = db.session.execute(
            select(Entity).filter_by(email=DEMO_USER, entity_type="user")
        ).scalar_one_or_none()
        if not user:
            user = Entity(entity_type="user", email=DEMO_USER, name="Demo User",
                          initials="DU", active=True)
            db.session.add(user)
        # Models without an owner are visible to everyone, so no access setup is needed.

        # The dev user must manage the demo project or /projects renders no
        # link to it (admins browse as normal users by default).
        dev_email = app.config.get("DEV_USER")
        dev = db.session.execute(
            select(Entity).filter_by(email=dev_email, entity_type="user")
        ).scalar_one_or_none() if dev_email else None
        if dev is None and dev_email:
            dev = Entity(entity_type="user", email=dev_email, name="Dev User",
                         initials="DU", active=True)
            db.session.add(dev)
        db.session.flush()

        project = db.session.execute(
            select(Entity).filter_by(name="example-bot", entity_type="project")
        ).scalar_one_or_none()
        if not project:
            # A project needs its owner, and the owner's manager row, from the start.
            owner = dev or user
            project = Entity(entity_type="project", name="example-bot", initials="EB", active=True,
                             owner_entity_id=owner.id)
            db.session.add(project)
            db.session.flush()
            db.session.add(EntityManager(user_entity_id=owner.id, project_entity_id=project.id))
            key = "sk_example_0123456789abcdef"
            db.session.add(APIKey(entity_id=project.id, name="example-key",
                                  created_by_entity_id=user.id,
                                  key_hash=hash_api_key(key),
                                  key_hint=f"{key[:7]}...{key[-4:]}"))
            db.session.flush()

        # An active, a monitoring, a revoked and an expired personal key, so the
        # profile shot shows Revoke, the Expires column, the Admin & Monitoring
        # Keys table and both revoked/expired badges.
        if dev:
            now = utcnow()
            expired_at = now - timedelta(days=1)
            for name, raw, key_type, revoked_at, revoked_by, expires_at, requests, tokens_in, tokens_out, cost, last_used in (
                ("my-script", "sk_myscript_0123456789abcd", KEY_TYPE_NORMAL, None, None, now + timedelta(days=30),
                 42, 9800, 3100, "0.84", now - timedelta(hours=2)),
                # Monitoring keys are never billed; they only list models, and each use is counted.
                ("uptime-monitor", "sk_monitor_uptime_0123456789", KEY_TYPE_MONITORING, None, None, None,
                 1440, 0, 0, "0", now - timedelta(minutes=5)),
                ("old-notebook", "sk_oldnotebook_0123456789ab", KEY_TYPE_NORMAL, now - timedelta(days=3), None, None,
                 17, 4200, 1300, "0.31", now - timedelta(days=4)),
                # Revoked by the expirer: no revoker, revoked_at == expires_at.
                ("weekly-report", "sk_weeklyreport_0123456789a", KEY_TYPE_NORMAL, expired_at, None, expired_at,
                 8, 2100, 700, "0.15", now - timedelta(days=2)),
            ):
                if not db.session.execute(select(APIKey).filter_by(entity_id=dev.id, name=name)).scalar_one_or_none():
                    db.session.add(APIKey(entity_id=dev.id, created_by_entity_id=dev.id, name=name,
                                          created_at=now - timedelta(days=30),
                                          key_type=key_type, **key_secret_fields(raw, key_type),
                                          revoked_at=revoked_at, revoked_by_entity_id=revoked_by,
                                          expires_at=expires_at, requests=requests, input_tokens=tokens_in,
                                          output_tokens=tokens_out, cost=Decimal(cost), last_used_at=last_used))

        if dev and not db.session.execute(
            select(EntityManager).filter_by(user_entity_id=dev.id, project_entity_id=project.id)
        ).scalar_one_or_none():
            db.session.add(EntityManager(user_entity_id=dev.id, project_entity_id=project.id))

        # A manager and a plain user, so the Members tab shows every role and its actions.
        manager = db.session.execute(
            select(Entity).filter_by(email=DEMO_MANAGER, entity_type="user")
        ).scalar_one_or_none()
        if not manager:
            manager = Entity(entity_type="user", email=DEMO_MANAGER, name="Demo Manager",
                             initials="DM", active=True)
            db.session.add(manager)
            db.session.flush()
        # Existing rows are reset to the seed role so re-runs stay reproducible.
        for member, role in ((manager, "manager"), (user, "user")):
            if member.id == project.owner_entity_id:
                continue
            row = db.session.execute(
                select(EntityManager).filter_by(user_entity_id=member.id, project_entity_id=project.id)
            ).scalar_one_or_none()
            if row:
                row.role = role
            else:
                db.session.add(EntityManager(user_entity_id=member.id, project_entity_id=project.id,
                                             role=role))

        # Give one model an owner so the admin Access card (model-access.png)
        # shows a populated example instead of "Everyone".
        owned = db.session.execute(
            select(ModelConfig).where(ModelConfig.active).order_by(ModelConfig.model_name)
        ).scalars().all()
        owned = owned[1] if len(owned) > 1 else None
        if dev and owned:
            owned.owner_entity_id = dev.id
        db.session.commit()
        owned_name = owned.model_name if owned else None

        cookie = app.session_interface.get_signing_serializer(app).dumps({
            "entity_uuid": str(user.uuid), "entity_name": user.name, "initials": user.initials,
            "entity_email": DEMO_USER, "gravatar_hash": ""})
        return model, cookie, owned_name


def ensure_audit_demo(app):
    """Seed a few audit log actions, once, so audit-log.png shows each kind of actor, target and action."""
    with app.app_context():
        if db.session.execute(select(AuditLog).where(AuditLog.key == "erased").limit(1)).first():
            return
        dev = db.session.execute(
            select(Entity).filter_by(email=app.config.get("DEV_USER"), entity_type="user")).scalar_one()
        user = db.session.execute(select(Entity).filter_by(email=DEMO_USER, entity_type="user")).scalar_one()
        manager = db.session.execute(select(Entity).filter_by(email=DEMO_MANAGER, entity_type="user")).scalar_one()
        project = db.session.execute(select(Entity).filter_by(name="example-bot", entity_type="project")).scalar_one()
        key = db.session.execute(select(APIKey).filter_by(entity_id=project.id, name="example-key")).scalar_one()
        model = db.session.execute(
            select(ModelConfig).where(ModelConfig.active).order_by(ModelConfig.model_name)).scalars().first()
        groups = []
        for name in ("demo-members", "demo-staff"):
            group = db.session.execute(select(Group).filter_by(name=name)).scalar_one_or_none()
            if not group:
                group = Group(name=name, active=True)
                db.session.add(group)
                db.session.flush()
            groups.append(group)
        start = utcnow() - timedelta(hours=6)

        def at(hours):
            return start + timedelta(hours=hours)

        signup = record_audit(user, "signup", actor=user, created_at=at(0))
        for group in groups:
            record_audit(user, "group", None, group_ref(group), note="auto-join", part_of=signup)
        record_audit(manager, "role", None, "manager", note=project_ref(project), actor=dev, created_at=at(1))
        created = record_audit(key, "created", actor=manager, created_at=at(2))
        record_audit(key, "owner", None, project_ref(project), part_of=created)
        record_audit(key, "key_type", None, "normal", part_of=created)
        reload = record_audit("config", "config.yaml reload", note="reload", created_at=at(3))
        record_audit(("config", "rate_limiting"), "rate_limiting.chat", "60/minute", "120/minute", part_of=reload)
        if model:
            record_audit(model, "input_cost_per_million", "0.054335", "0.056721", part_of=reload)
        record_audit(project, "owner", ERASED_USER_TOKEN, user_ref(dev), actor=dev, created_at=at(4))
        record_audit("user", "erased", created_at=at(5))
        db.session.commit()


def launch(pw):
    try:
        return pw.chromium.launch()
    except Exception:
        exe = os.environ.get("CHROME_PATH")
        if exe:
            return pw.chromium.launch(executable_path=exe)
        raise


def hide_chrome(page):
    page.add_style_tag(content=HIDE_CSS)
    page.evaluate("() => { const s = document.querySelector('skip-to-content'); if (s) s.remove(); }")
    page.wait_for_timeout(200)


def main():
    app = create_app()
    model, cookie, owned_name = ensure_demo_data(app)
    ensure_audit_demo(app)
    os.makedirs(OUT, exist_ok=True)

    with sync_playwright() as pw:
        b = launch(pw)

        # ---- admin views ----
        actx = b.new_context(viewport={"width": 1280, "height": 900}, device_scale_factor=2)
        page = actx.new_page()
        page.goto(BASE + "/devlogin", wait_until="networkidle")

        # Open the seeded conversation so the shot shows a reply with its copy
        # button and the enabled copy-all button in the message area.
        page.goto(BASE + "/chat", wait_until="networkidle")
        page.click(".conv-item")
        page.wait_for_selector(".chat-bubble-assistant")
        page.evaluate("document.activeElement.blur()")  # no focus ring on the input
        hide_chrome(page)
        page.screenshot(path=f"{OUT}/chat.png")
        print("chat.png")

        def shot(path, name, full=False, check=None, click=None):
            """``click``: (row selector, text in the row, selector within it) of a control to click first."""
            page.goto(BASE + path, wait_until="networkidle")
            if check:
                page.check(check)
                page.evaluate("document.activeElement.blur()")
            if click:
                page.locator(click[0]).filter(has_text=click[1]).locator(click[2]).click()
                page.evaluate("document.activeElement.blur()")
                page.mouse.move(0, 0)  # no hover style on the clicked control
            page.wait_for_timeout(1200)
            hide_chrome(page)
            page.screenshot(path=f"{OUT}/{name}.png", full_page=full)
            print(f"{name}.png")

        shot("/models", "models")
        shot("/usage", "usage", full=True)
        shot("/projects", "projects")
        page.goto(BASE + "/projects", wait_until="networkidle")
        href = page.eval_on_selector("a[href*='/projects/']", "e => e.getAttribute('href')")
        shot(href, "project-detail", full=True)
        shot("/profile", "profile", full=True, check="#show-revoked-cb")

        # The admin-only shots below need admin mode, so flip the toggle first.
        page.goto(BASE + "/profile", wait_until="networkidle")
        page.evaluate("""async () => {
            const token = document.querySelector('meta[name="csrf-token"]').content;
            await fetch('/profile/settings/admin-mode', {
                method: 'POST',
                headers: {'Content-Type': 'application/json', 'X-CSRFToken': token},
                body: JSON.stringify({enabled: true}),
            });
        }""")
        # One action expanded: the config.yaml reload with its config and model changes.
        shot("/admin/audit", "audit-log", full=True,
             click=("#auditBody tr.audit-action", "Config reloaded", ".audit-toggle"))

        # Admin-only Access card on an owned model's detail page (cropped to the card).
        if owned_name:
            page.goto(f"{BASE}/models/{owned_name}", wait_until="networkidle")
            page.wait_for_timeout(1200)
            hide_chrome(page)
            card = page.query_selector("#model-access-edit-btn")
            if card:
                card.evaluate("btn => btn.closest('.card').scrollIntoView()")
                page.query_selector("#model-access-edit-btn").evaluate(
                    "btn => btn.closest('.card').id = 'shot-access-card'")
                page.locator("#shot-access-card").screenshot(path=f"{OUT}/model-access.png")
                print("model-access.png (admin)")
        actx.close()

        # ---- non-admin view (no admin-only endpoint URLs) ----
        uctx = b.new_context(viewport={"width": 1280, "height": 760}, device_scale_factor=2)
        uctx.add_cookies([{"name": "session", "value": cookie, "domain": urlhost(), "path": "/"}])
        up = uctx.new_page()
        up.goto(f"{BASE}/models/{model}", wait_until="networkidle")
        up.wait_for_timeout(1500)
        hide_chrome(up)
        up.screenshot(path=f"{OUT}/model-detail.png")  # viewport only; HF READMEs are long
        print("model-detail.png (non-admin)")
        uctx.close()
        b.close()


def urlhost():
    from urllib.parse import urlparse
    return urlparse(BASE).hostname


if __name__ == "__main__":
    main()
