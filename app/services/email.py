"""Envio de email por SMTP (convites e reposição de senha).

Sem `SMTP_HOST` configurado, não há envio: regista-se um aviso e devolve-se `False`
(em desenvolvimento, os endpoints devolvem o token na resposta para permitir testes).
"""

import logging
import smtplib
from email.message import EmailMessage

from sqlalchemy import event
from sqlalchemy.orm import Session

from app.core.config import get_settings

logger = logging.getLogger("clacs.email")


def send_after_commit(db: Session, to: str, subject: str, body: str,
                      attachments: list[tuple[str, bytes, str]] | None = None, reply_to: str | None = None) -> None:
    """Envia só quando a transacção ficar gravada; se for desfeita, o email não sai."""
    db.info.setdefault("emails", []).append((to, subject, body, attachments, reply_to))


@event.listens_for(Session, "after_commit")
def _send_pending(db: Session) -> None:
    for args in db.info.pop("emails", []):
        try:
            send_email(*args)
        except Exception:  # noqa: BLE001 — já está gravado: o email não pode transformar o sucesso em erro
            logger.exception("Falha ao preparar email para %s.", args[0])


@event.listens_for(Session, "after_rollback")
def _drop_pending(db: Session) -> None:
    db.info.pop("emails", None)


def send_email(
    to: str,
    subject: str,
    body: str,
    attachments: list[tuple[str, bytes, str]] | None = None,
    reply_to: str | None = None,
) -> bool:
    """Envia um email de texto simples, com anexos opcionais (nome, bytes, mimetype).

    Devolve True se foi entregue ao servidor SMTP.
    """
    s = get_settings()
    if not s.smtp_configured:
        logger.warning("SMTP não configurado; email para %s não enviado (assunto: %s).", to, subject)
        return False
    msg = EmailMessage()
    msg["From"] = s.smtp_from
    msg["To"] = to
    msg["Subject"] = subject
    if reply_to:
        msg["Reply-To"] = reply_to
    msg.set_content(body)
    for filename, data, mimetype in attachments or []:
        maintype, _, subtype = mimetype.partition("/")
        msg.add_attachment(data, maintype=maintype or "application", subtype=subtype or "octet-stream", filename=filename)
    try:
        with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=15) as server:
            if s.smtp_tls:
                server.starttls()
            if s.smtp_user:
                server.login(s.smtp_user, s.smtp_password)
            server.send_message(msg)
        return True
    except Exception:  # noqa: BLE001 — o envio nunca deve derrubar o pedido
        logger.exception("Falha ao enviar email para %s (assunto: %s).", to, subject)
        return False
