"""
Отправка писем по SMTP из приложения (без почтового клиента).
Поддерживает SSL (порт 465) и STARTTLS (порт 587).
"""

import smtplib
import ssl
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.utils import formataddr, formatdate


def send_email(smtp_host: str, smtp_port: int, use_ssl: bool,
               username: str, password: str,
               from_addr: str, to_addr: str,
               subject: str, body: str,
               from_name: str = "ScreenToNVR",
               timeout: int = 20) -> None:
    """
    Отправляет письмо. Бросает исключение при ошибке.
    use_ssl=True  -> SMTP_SSL (обычно порт 465)
    use_ssl=False -> SMTP + STARTTLS (обычно порт 587)
    """
    msg = MIMEMultipart()
    msg["From"] = formataddr((from_name, from_addr))
    msg["To"] = to_addr
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg.attach(MIMEText(body, "plain", "utf-8"))

    context = ssl.create_default_context()

    if use_ssl:
        with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=timeout, context=context) as server:
            server.login(username, password)
            server.sendmail(from_addr, [to_addr], msg.as_string())
    else:
        with smtplib.SMTP(smtp_host, smtp_port, timeout=timeout) as server:
            server.ehlo()
            server.starttls(context=context)
            server.ehlo()
            server.login(username, password)
            server.sendmail(from_addr, [to_addr], msg.as_string())
