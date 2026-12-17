"""Envio de email por SMTP (convites e reposição de senha).

Sem `SMTP_HOST` configurado, não há envio: regista-se um aviso e devolve-se `False`
(em desenvolvimento, os endpoints devolvem o token na resposta para permitir testes).
"""

import logging
import smtplib
from email.message import EmailMessage

from app.core.config import get_settings

logger = logging.getLogger("clacs.email")


def send_email(
    to: str,
    subject: str,
    body: str,
    attachments: list[tuple[str, bytes, str]] | None = None,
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
