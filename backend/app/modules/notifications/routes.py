from flask import Blueprint, request, jsonify
from flask_jwt_extended import jwt_required, get_jwt_identity, get_jwt
import logging
import threading
from datetime import datetime, timezone

from app.database.connection import get_db_connection
from app.core.webpush_service import (
    delete_push_subscription,
    get_or_create_vapid_keys,
    save_push_subscription,
    send_push_to_user,
)
from app.modules.notifications.repositories import NotificationRepository
from app.modules.notifications.services import NotificationService
from app.modules.notifications.schemas import NotificationResponse
from app.core.authorization import require_permission, ScopeType, AccessDeniedError
from app.core.responses import ApiResponse

logger = logging.getLogger("matzevet.modules.notifications.routes")

notifications_bp = Blueprint("notifications", __name__)

# Initialize dependencies
notif_repo = NotificationRepository()
notif_service = NotificationService(notification_repo=notif_repo)


def _get_aliases(identifier: str):
    """Resolves all database aliases (user_id, username, employee_id, and support aliases)."""
    aliases = {str(identifier).lower()}
    if str(identifier).lower() in ["1", "admin", "admin-support", "691b0694-1c0f-49de-9213-1f4ed4ea2936"]:
        aliases.update(["1", "admin", "admin-support", "691b0694-1c0f-49de-9213-1f4ed4ea2936"])
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT u.id, u.username, e.id, e.employee_number
                    FROM security.users u
                    LEFT JOIN workforce.employees e ON e.user_id = u.id OR e.employee_number::text = u.username
                    WHERE u.id::text = %s OR u.username = %s OR e.id::text = %s OR e.employee_number = %s;
                """, (str(identifier), str(identifier), str(identifier), str(identifier)))
                for r in cur.fetchall():
                    for item in r:
                        if item:
                            aliases.add(str(item).lower())
    except Exception as e:
        logger.error(f"Error resolving aliases for {identifier}: {e}")
    return tuple(aliases)


def _get_user_info(user_id: str):
    """Helper to fetch sender's first and last name."""
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT u.id, u.username, e.first_name, e.last_name, e.id
                    FROM security.users u
                    LEFT JOIN workforce.employees e ON e.user_id = u.id OR e.employee_number::text = u.username
                    WHERE u.id::text = %s OR u.username = %s;
                """, (str(user_id), str(user_id)))
                row = cur.fetchone()
                if row:
                    u_id, username, e_first, e_last, e_id = row
                    first = e_first or username or "משתמש"
                    last = e_last or ""
                    return {
                        "first_name": first,
                        "last_name": last,
                        "user_id": str(u_id),
                        "emp_id": str(e_id) if e_id else str(u_id),
                        "is_admin": (username == "admin" or str(u_id) == "691b0694-1c0f-49de-9213-1f4ed4ea2936")
                    }
    except Exception as e:
        logger.error(f"Error fetching user info for {user_id}: {e}")
    return {"first_name": "משתמש", "last_name": "", "user_id": str(user_id), "emp_id": str(user_id), "is_admin": False}


@notifications_bp.route("/notifications", methods=["GET"])
@require_permission("notifications.view", ScopeType.ORGANIZATION_UNIT)
def list_notifications():
    """Lists alerts and messages accessible within the commander's organizational hierarchy."""
    user_id = get_jwt_identity()
    claims = get_jwt()
    tenant_id = claims.get("tenant_id")
    status_filter = request.args.get("status")

    results = notif_service.list_notifications(tenant_id, user_id, status_filter)
    serialized = [NotificationResponse.model_validate(n).model_dump() for n in results]
    
    return ApiResponse.success(data=serialized)


@notifications_bp.route("/notifications/<notification_id>/read", methods=["PUT"])
@require_permission("notifications.manage", ScopeType.ORGANIZATION_UNIT)
def mark_read(notification_id):
    """Marks a specific operational alert as read."""
    user_id = get_jwt_identity()
    claims = get_jwt()
    tenant_id = claims.get("tenant_id")

    try:
        success = notif_service.mark_read(notification_id, tenant_id, user_id)
        if not success:
            return ApiResponse.error(message="Notification not found or already read.", error_code="NOT_FOUND", status_code=404)
    except AccessDeniedError as e:
        return ApiResponse.error(message=str(e), error_code="FORBIDDEN", status_code=403)
    except ValueError as e:
        return ApiResponse.error(message=str(e), error_code="BAD_REQUEST", status_code=400)

    return ApiResponse.success(message="Notification marked as read successfully.")


@notifications_bp.route("/notifications/read-all", methods=["PUT"])
@require_permission("notifications.manage", ScopeType.ORGANIZATION_UNIT)
def mark_all_read():
    """Marks all scoped alerts as read for the current session user."""
    user_id = get_jwt_identity()
    claims = get_jwt()
    tenant_id = claims.get("tenant_id")

    notif_service.mark_all_read(tenant_id, user_id)
    return ApiResponse.success(message="All scoped notifications marked as read.")


@notifications_bp.route("/notifications/send", methods=["POST"])
@jwt_required(optional=True)
def send_chat_notification():
    """Endpoint for sending chat / direct / group notifications."""
    try:
        user_id = get_jwt_identity() or "default-user"
        claims = get_jwt() if get_jwt_identity() else {}
        tenant_id = claims.get("tenant_id") or "default-tenant"
        data = request.get_json() or {}

        title = data.get("title") or "הודעה חדשה בצ'אט"
        description = data.get("description") or data.get("message") or ""
        
        recipient_id = data.get("recipient_id")
        recipient_ids = data.get("recipient_ids") or []
        if recipient_id and str(recipient_id) not in [str(r) for r in recipient_ids]:
            recipient_ids.append(recipient_id)

        if not recipient_ids or not description.strip():
            return jsonify({"error": "Missing recipients or description"}), 400

        sender_info = _get_user_info(user_id)
        sender_first = sender_info.get("first_name", "")
        sender_last = sender_info.get("last_name", "")
        effective_sender_id = sender_info.get("user_id") or str(user_id)

        created_records = []
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                for rec_id in recipient_ids:
                    # If sending to support team (1 / admin), normalize recipient_id
                    rec_str = str(rec_id)
                    cur.execute("""
                        INSERT INTO core.chat_messages (
                            tenant_id, sender_id, sender_first, sender_last, recipient_id, title, description, created_at
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())
                        RETURNING id, sender_id, recipient_id, title, description, created_at, sender_first, sender_last;
                    """, (
                        str(tenant_id), str(effective_sender_id), sender_first, sender_last,
                        rec_str, title, description.strip()
                    ))
                    row = cur.fetchone()
                    if row:
                        created_records.append({
                            "id": row[0],
                            "sender_id": row[1],
                            "recipient_id": row[2],
                            "title": row[3],
                            "description": row[4],
                            "created_at": row[5].isoformat() if hasattr(row[5], "isoformat") else str(row[5]),
                            "sender_first": row[6],
                            "sender_last": row[7]
                        })
                conn.commit()

        # Dispatch real Web Push in background for recipients with installed PWA/push permissions
        def _dispatch_push():
            for rec_id in recipient_ids:
                try:
                    aliases = list(_get_aliases(str(rec_id)))
                    send_push_to_user(
                        aliases,
                        title=title,
                        body=description.strip(),
                        url="/messaging?tab=messages",
                        tag=f"chat-{effective_sender_id}",
                    )
                except Exception as push_err:
                    logger.warning(f"Background push failed for {rec_id}: {push_err}")

        threading.Thread(target=_dispatch_push, daemon=True).start()

        return jsonify({"success": True, "data": created_records, "message": "ההודעה נשלחה בהצלחה"}), 200
    except Exception as e:
        logger.error(f"Error sending chat message: {e}", exc_info=True)
        return jsonify({"error": f"Failed to send notification: {str(e)}"}), 500


@notifications_bp.route("/notifications/messages/conversation/<recipient_id>", methods=["GET"])
@jwt_required(optional=True)
def get_chat_conversation(recipient_id):
    """Fetches full conversation message history between current user and specified recipient."""
    try:
        user_id = get_jwt_identity() or "default-user"
        claims = get_jwt() if get_jwt_identity() else {}
        tenant_id = claims.get("tenant_id") or "default-tenant"

        user_aliases = _get_aliases(user_id)
        recipient_aliases = _get_aliases(recipient_id)

        with get_db_connection() as conn:
            with conn.cursor() as cur:
                # Mark incoming unread messages in this conversation as read
                cur.execute("""
                    UPDATE core.chat_messages
                    SET read_at = NOW()
                    WHERE LOWER(recipient_id) IN %s
                      AND LOWER(sender_id) IN %s
                      AND read_at IS NULL;
                """, (user_aliases, recipient_aliases))
                conn.commit()

                cur.execute("""
                    SELECT id, sender_id, recipient_id, title, description, created_at, sender_first, sender_last
                    FROM core.chat_messages
                    WHERE (
                        (LOWER(sender_id) IN %s AND LOWER(recipient_id) IN %s)
                        OR 
                        (LOWER(sender_id) IN %s AND LOWER(recipient_id) IN %s)
                    )
                    ORDER BY created_at ASC;
                """, (user_aliases, recipient_aliases, recipient_aliases, user_aliases))
                rows = cur.fetchall()

                messages = []
                for row in rows:
                    messages.append({
                        "id": row[0],
                        "sender_id": row[1],
                        "recipient_id": row[2],
                        "title": row[3],
                        "description": row[4],
                        "created_at": row[5].isoformat() if hasattr(row[5], "isoformat") else str(row[5]),
                        "sender_first": row[6] or "",
                        "sender_last": row[7] or ""
                    })

                return jsonify(messages), 200
    except Exception as e:
        logger.error(f"Error fetching conversation for recipient {recipient_id}: {e}", exc_info=True)
        return jsonify([]), 200


@notifications_bp.route("/notifications/messages", methods=["GET"])
@jwt_required(optional=True)
def list_user_messages_overview():
    """Returns conversation summaries (last message and unread count) for all contacts."""
    try:
        user_id = get_jwt_identity() or "default-user"
        user_aliases = _get_aliases(user_id)

        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT id, sender_id, recipient_id, title, description, created_at, read_at
                    FROM core.chat_messages
                    WHERE LOWER(sender_id) IN %s OR LOWER(recipient_id) IN %s
                    ORDER BY created_at DESC;
                """, (user_aliases, user_aliases))
                rows = cur.fetchall()

                conversations = {}
                for row in rows:
                    m_id, s_id, r_id, title, desc, created_at, read_at = row
                    is_incoming = str(r_id).lower() in user_aliases
                    partner_id = str(s_id) if is_incoming else str(r_id)

                    # Normalize support / admin aliases so they map consistently
                    if partner_id.lower() in ["1", "admin", "admin-support", "691b0694-1c0f-49de-9213-1f4ed4ea2936"]:
                        partner_id = "691b0694-1c0f-49de-9213-1f4ed4ea2936"

                    if partner_id not in conversations:
                        conversations[partner_id] = {
                            "other_id": partner_id,
                            "last_message_id": m_id,
                            "description": desc,
                            "title": title,
                            "created_at": created_at.isoformat() if hasattr(created_at, "isoformat") else str(created_at),
                            "unread_count": 0
                        }

                    if is_incoming and not read_at:
                        conversations[partner_id]["unread_count"] += 1

                return jsonify(list(conversations.values())), 200
    except Exception as e:
        logger.error(f"Error fetching messages overview: {e}", exc_info=True)
        return jsonify([]), 200


@notifications_bp.route("/notifications/messages/conversation/<recipient_id>", methods=["DELETE"])
@jwt_required(optional=True)
def delete_chat_conversation(recipient_id):
    """Clears conversation history between current user and specified recipient."""
    try:
        user_id = get_jwt_identity() or "default-user"
        user_aliases = _get_aliases(user_id)
        recipient_aliases = _get_aliases(recipient_id)

        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    DELETE FROM core.chat_messages
                    WHERE (
                        (LOWER(sender_id) IN %s AND LOWER(recipient_id) IN %s)
                        OR 
                        (LOWER(sender_id) IN %s AND LOWER(recipient_id) IN %s)
                    );
                """, (user_aliases, recipient_aliases, recipient_aliases, user_aliases))
                conn.commit()

        return jsonify({"success": True, "message": "Conversation history deleted"}), 200
    except Exception as e:
        logger.error(f"Error deleting conversation with {recipient_id}: {e}", exc_info=True)
        return jsonify({"error": str(e)}), 500


@notifications_bp.route("/notifications/push/vapid-public-key", methods=["GET"])
def get_vapid_public_key():
    """Returns the server's public VAPID key for Web Push subscriptions."""
    try:
        public_key, _ = get_or_create_vapid_keys()
        return jsonify({"success": True, "public_key": public_key}), 200
    except Exception as e:
        logger.error(f"Error fetching VAPID public key: {e}", exc_info=True)
        return jsonify({"success": False, "error": "שגיאה בקבלת מפתח התראות"}), 500


@notifications_bp.route("/notifications/push/subscribe", methods=["POST"])
@jwt_required()
def subscribe_web_push():
    """Registers or updates a device Web Push subscription for the authenticated user."""
    user_id = get_jwt_identity()
    data = request.get_json() or {}
    subscription = data.get("subscription") or data
    user_agent = request.headers.get("User-Agent", "")
    saved = save_push_subscription(str(user_id), subscription, user_agent=user_agent)
    if not saved:
        return jsonify({"success": False, "error": "מנוי התראות אינו תקין"}), 400
    return jsonify({"success": True, "message": "המכשיר נרשם לקבלת התראות בהצלחה"}), 200


@notifications_bp.route("/notifications/push/unsubscribe", methods=["POST"])
@jwt_required()
def unsubscribe_web_push():
    """Removes a Web Push subscription endpoint."""
    data = request.get_json() or {}
    endpoint = data.get("endpoint") or (data.get("subscription") or {}).get("endpoint")
    delete_push_subscription(endpoint)
    return jsonify({"success": True, "message": "רישום ההתראות הוסר"}), 200


@notifications_bp.route("/notifications/push/test", methods=["POST"])
@jwt_required()
def test_web_push():
    """Sends a real test Web Push notification to the current user's registered devices."""
    user_id = get_jwt_identity()
    aliases = list(_get_aliases(str(user_id)))
    result = send_push_to_user(
        aliases,
        title="בדיקת התראות Nexus ✅",
        body="מעולה! המכשיר שלך מוגדר ומחובר לקבלת התראות בזמן אמת.",
        url="/",
        tag="test-webpush",
    )
    return jsonify({"success": True, **result}), 200
