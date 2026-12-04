import hashlib
import logging
from http import HTTPStatus
from uuid import UUID

from flask import Blueprint, abort, current_app, g, jsonify, redirect, render_template, request, session, url_for
from flask_wtf.csrf import generate_csrf
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from lumen.decorators import login_session
from lumen.extensions import db, oauth
from lumen.models.auth_request import AuthRequest
from lumen.models.entity import Entity
from lumen.models.entity_balance import EntityBalance
from lumen.models.entity_manager import EntityManager, ProjectInvitation, get_managed_projects
from lumen.models.group import Group
from lumen.models.group_member import GroupMember
from lumen.services.llm import get_pool_limit
from lumen.timeutils import utcnow

auth_bp = Blueprint("auth", __name__)
logger = logging.getLogger(__name__)


def gravatar_md5(email: str) -> str:
    return hashlib.md5(email.strip().lower().encode(), usedforsecurity=False).hexdigest()


def make_initials(name: str) -> str:
    parts = name.strip().split()
    if len(parts) >= 2:
        return (parts[0][0] + parts[-1][0]).upper()
    if len(parts) == 1 and parts[0]:
        return parts[0][:2].upper()
    return "??"


def _group_ids_from_rules(userinfo: dict) -> set:
    """Group ids whose auto-join rules all match this login's userinfo claims.

    Rules live in the database (group_rules table) and are edited on the group
    detail page. A group matches only when it is active AND auto_join is set
    AND it has at least one rule AND every rule matches — an empty rule set
    fails closed, since matching it would silently add every user to the
    group. Deactivating a group pauses its auto-join: it stops matching here,
    so the reconciler removes its auto-memberships at each member's next
    login (and re-adds them after reactivation).
    """

    def _rule_matches(rule):
        # Claims are provider-controlled and not always strings: booleans
        # (email_verified), numbers, or lists (CILogon's is_member_of). Match
        # against the string form of each element so a misconfigured rule can
        # never raise inside the login callback and take out every sign-in.
        raw = userinfo.get(rule.field)
        if raw is None:
            values = [""]
        elif isinstance(raw, (list, tuple)):
            values = [str(v) for v in raw]
        else:
            values = [str(raw)]
        if rule.match == "contains":
            return any(rule.value in v for v in values)
        if rule.match == "equals":
            return any(v == rule.value for v in values)
        return False

    matched = set()
    groups = db.session.execute(
        select(Group)
        .options(selectinload(Group.rules))  # login is hot; avoid a lazy load per group
        .where(Group.auto_join == True, Group.active == True)  # noqa: E712 — SQL comparison, not a truth check
    ).scalars().all()
    for group in groups:
        if group.rules and all(_rule_matches(rule) for rule in group.rules):
            matched.add(group.id)
    return matched


def _reconcile_group_memberships(entity: Entity, desired_ids: set) -> None:
    """Add missing and remove stale config_managed group memberships for entity."""
    existing_members = db.session.execute(select(GroupMember).filter_by(entity_id=entity.id)).scalars().all()
    existing_by_group = {m.group_id: m for m in existing_members}
    for group_id, member in existing_by_group.items():
        if member.config_managed and group_id not in desired_ids:
            db.session.delete(member)
    for group_id in desired_ids:
        if group_id not in existing_by_group:
            db.session.add(GroupMember(group_id=group_id, entity_id=entity.id, config_managed=True))


def sync_auto_memberships(entity: Entity, userinfo=None, extra_groups=None):
    """Reconcile auto-assigned group memberships at login. Does not commit.

    Desired memberships are: any extra_groups (dev login) and groups whose
    auto-join rules all match userinfo. Names that don't resolve to an
    existing group are ignored — nothing here creates groups. Explicit
    membership is managed on the group pages and is untouched.
    """
    session.pop("_nav", None)
    desired_names = []
    for name in extra_groups or []:
        if name not in desired_names:
            desired_names.append(name)

    desired_ids = set()
    for name in desired_names:
        group = db.session.execute(select(Group).filter_by(name=name, active=True)).scalar_one_or_none()
        if group:
            desired_ids.add(group.id)
    if userinfo:
        rule_ids = _group_ids_from_rules(userinfo)
        if not rule_ids:
            logger.warning(
                "No auto-join group matched login: email=%r affiliation=%r idp=%r",
                userinfo.get("email"), userinfo.get("affiliation"), userinfo.get("idp"),
            )
        desired_ids |= rule_ids

    _reconcile_group_memberships(entity, desired_ids)

    # Initialize coin balance on first login so usage page shows starting coins immediately
    balance = db.session.execute(select(EntityBalance).filter_by(entity_id=entity.id)).scalar_one_or_none()
    if balance is None:
        pool = get_pool_limit(entity.id)
        if pool is not None and pool.max_coins != -2:
            starting_coins = pool.starting_coins
            db.session.add(EntityBalance(
                entity_id=entity.id,
                coins_left=starting_coins,
                last_refill_at=utcnow(),
            ))


@auth_bp.route("/")
def landing():
    if g.get("entity") is not None:
        return _post_login_redirect()
    has_provider = hasattr(oauth, "provider")
    has_dev = bool(current_app.config.get("DEV_USER"))
    return render_template("landing.html", has_provider=has_provider, has_dev=has_dev)


def _post_login_redirect():
    """Where to send a user that just signed in.

    An OAuth key-request page (/device, /oauth/authorize) stashes its fixed
    internal destination in the session before bouncing through here; the
    stash is only ever set by our own views via url_for/full_path, so this
    cannot be pointed at an external URL.
    """
    return redirect(session.pop("oauth_return_to", None) or url_for("chat.chat_page"))


@auth_bp.route("/login")
def login():
    redirect_uri = url_for("auth.callback", _external=True)
    params = current_app.config.get("OAUTH2_PARAMS", {})
    return oauth.provider.authorize_redirect(redirect_uri=redirect_uri, **params)



@auth_bp.route("/devlogin")
def devlogin():
    email = current_app.config.get("DEV_USER")
    if not email:
        return "Dev login not configured.", HTTPStatus.FORBIDDEN
    # Dev login bypasses OAuth, so restrict it to debug mode (local development).
    # We gate on the server-controlled debug flag rather than request.remote_addr,
    # which a co-located reverse proxy can mask as localhost.
    if not current_app.debug:
        abort(HTTPStatus.NOT_FOUND)
    dev_groups = current_app.config.get("DEV_USER_GROUPS", [])
    name = email.split("@")[0]

    entity = db.session.execute(select(Entity).filter_by(email=email, entity_type="user")).scalar_one_or_none()
    if not entity:
        entity = Entity(
            entity_type="user",
            email=email,
            name=name,
            initials=make_initials(name),
            gravatar_hash=gravatar_md5(email),
            active=True,
        )
        db.session.add(entity)
        db.session.flush()

    sync_auto_memberships(entity, extra_groups=dev_groups)
    db.session.commit()

    login_session(entity)
    return _post_login_redirect()


@auth_bp.route("/callback")
def callback():
    token = oauth.provider.authorize_access_token()
    userinfo = token.get("userinfo") or oauth.provider.userinfo()

    email = userinfo.get("email")
    if not email:
        return "OAuth2 provider did not return an email address.", HTTPStatus.BAD_REQUEST

    # Reject an email the provider explicitly marks unverified (account-takeover guard).
    # A missing email_verified claim is allowed; oauth2.allow_unverified_email accepts even false.
    ev = userinfo.get("email_verified")
    email_unverified = ev is False or (isinstance(ev, str) and ev.strip().lower() == "false")
    if email_unverified and not current_app.config.get("OAUTH2_ALLOW_UNVERIFIED_EMAIL", False):
        return "Your identity provider reports this email address as unverified.", HTTPStatus.FORBIDDEN

    # Authlib validated the returned state above. Only the project device view
    # issues states in this namespace; never infer the flow from a return URL.
    state = request.args.get("state", "")
    verified = ev is True or (isinstance(ev, str) and ev.lower() == "true")
    device = None
    if state.startswith("project:"):
        if not verified:
            abort(HTTPStatus.FORBIDDEN)
        device = db.session.scalar(select(AuthRequest).where(
            AuthRequest.uuid == UUID(state.split(":")[1]), AuthRequest.flow == "device",
            AuthRequest.status == "pending", AuthRequest.expires_at > utcnow(),
        ))
        if device is None:
            abort(HTTPStatus.BAD_REQUEST)

    invitations = db.session.scalars(select(ProjectInvitation).filter_by(email=email).with_for_update()).all() if verified else []

    name = userinfo.get("name") or userinfo.get("given_name") or email.split("@")[0]

    entity = db.session.execute(select(Entity).filter_by(email=email, entity_type="user")).scalar_one_or_none()
    if not entity:
        if device and not invitations:
            abort(HTTPStatus.FORBIDDEN)
        entity = Entity(
            entity_type="user",
            email=email,
            name=name,
            initials=make_initials(name),
            gravatar_hash=gravatar_md5(email),
            active=True,
        )
        db.session.add(entity)
        db.session.flush()
    elif not entity.active:
        return "Account disabled.", HTTPStatus.FORBIDDEN
    else:
        entity.name = name
        entity.initials = make_initials(name)

    for invite in invitations:
        if not db.session.scalar(select(EntityManager.id).filter_by(user_entity_id=entity.id, project_entity_id=invite.project_id)):
            db.session.add(EntityManager(user_entity_id=entity.id, project_entity_id=invite.project_id, role="user"))
        db.session.delete(invite)
    if device:
        if not any(p.active for p in get_managed_projects(entity.id)):
            abort(HTTPStatus.FORBIDDEN)
        db.session.commit()
        session.pop("project_consent_request_id", None)
        session.pop("device_project_code", None)
        session.pop("oauth_return_to", None)
        session["project_approval"] = [str(device.uuid), str(entity.uuid)]
        return redirect(url_for("oauth.device_page", code=device.user_code, project="1"))

    sync_auto_memberships(entity, userinfo=userinfo)
    db.session.commit()

    login_session(entity)
    return _post_login_redirect()


@auth_bp.route("/csrf-token")
def csrf_token():
    # Issue a freshly-timestamped CSRF token so long-lived pages can refresh
    # before the WTF_CSRF_TIME_LIMIT (1h) expires.
    return jsonify({"token": generate_csrf()})


@auth_bp.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("auth.landing"))
