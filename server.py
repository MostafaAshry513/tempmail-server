import os
import sys
import sqlite3
import random
import string
import time
import uuid
import email
import logging
from email.policy import default
from email.utils import parseaddr
import asyncio
from aiosmtpd.controller import Controller
from fastapi import FastAPI, Request, Query, HTTPException
from fastapi.responses import JSONResponse, HTMLResponse
from fastapi.middleware.cors import CORSMiddleware
import uvicorn

# Configuration
DB_PATH = "/root/tempmail_server/temp_mail.db"
DEFAULT_DOMAIN = "mostafa.lu"
API_PORT = 5005
SMTP_PORT = 25

# Logging setup
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout)
    ]
)
logger = logging.getLogger("tempmail")

# Database setup
def init_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS emails (
            address TEXT PRIMARY KEY,
            created_at INTEGER
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS messages (
            id TEXT PRIMARY KEY,
            address TEXT,
            from_addr TEXT,
            subject TEXT,
            text TEXT,
            html TEXT,
            received_at INTEGER
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_messages_address ON messages(address)")
    conn.commit()
    conn.close()
    logger.info("Database initialized successfully.")

def cleanup_old_data():
    try:
        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()
        # 24 hours ago in milliseconds
        one_day_ago = int(time.time() * 1000) - (24 * 60 * 60 * 1000)
        cursor.execute("DELETE FROM messages WHERE received_at < ?", (one_day_ago,))
        cursor.execute("DELETE FROM emails WHERE created_at < ?", (one_day_ago,))
        deleted_msgs = cursor.rowcount
        conn.commit()
        conn.close()
        if deleted_msgs > 0:
            logger.info(f"Cleaned up {deleted_msgs} expired messages (older than 24h).")
    except Exception as e:
        logger.error(f"Error during scheduled database cleanup: {e}")

# Random email generator
def generate_random_address(domain=DEFAULT_DOMAIN):
    prefix = "".join(random.choices(string.ascii_lowercase + string.digits, k=8))
    return f"{prefix}@{domain}"

# Custom SMTP Handler
class TempMailSMTPHandler:
    async def handle_DATA(self, server, session, envelope):
        try:
            peer = session.peer
            mail_from = envelope.mail_from
            rcpt_tos = envelope.rcpt_tos
            content = envelope.content  # bytes
            
            logger.info(f"SMTP: Incoming mail from {mail_from} to {rcpt_tos} (peer {peer})")
            
            # Parse email content
            msg = email.message_from_bytes(content, policy=default)
            
            # Extract basic headers
            subject = msg.get('subject', '')
            from_raw = msg.get('from', '')
            _, from_addr = parseaddr(from_raw)
            if not from_addr:
                from_addr = mail_from
                
            text_body = ""
            html_body = ""
            
            # Extract bodies
            if msg.is_multipart():
                for part in msg.walk():
                    content_type = part.get_content_type()
                    content_disposition = str(part.get("Content-Disposition", ""))
                    if "attachment" in content_disposition:
                        continue
                    if content_type == "text/plain":
                        try:
                            charset = part.get_content_charset() or 'utf-8'
                            text_body += part.get_payload(decode=True).decode(charset, errors='replace')
                        except Exception as e:
                            logger.error(f"Error decoding plain text body: {e}")
                    elif content_type == "text/html":
                        try:
                            charset = part.get_content_charset() or 'utf-8'
                            html_body += part.get_payload(decode=True).decode(charset, errors='replace')
                        except Exception as e:
                            logger.error(f"Error decoding HTML body: {e}")
            else:
                content_type = msg.get_content_type()
                charset = msg.get_content_charset() or 'utf-8'
                if content_type == "text/plain":
                    try:
                        text_body = msg.get_payload(decode=True).decode(charset, errors='replace')
                    except Exception as e:
                        logger.error(f"Error decoding body: {e}")
                elif content_type == "text/html":
                    try:
                        html_body = msg.get_payload(decode=True).decode(charset, errors='replace')
                    except Exception as e:
                        logger.error(f"Error decoding body: {e}")
            
            received_at = int(time.time() * 1000)
            
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
            
            for rcpt in rcpt_tos:
                rcpt = rcpt.strip().lower()
                # Accept all messages ending in .lu or .icu (or any other domain to be super-robust)
                msg_id = str(uuid.uuid4())
                cursor.execute("""
                    INSERT INTO messages (id, address, from_addr, subject, text, html, received_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (msg_id, rcpt, from_addr, subject, text_body, html_body, received_at))
                logger.info(f"Saved message {msg_id} in DB for recipient: {rcpt}")
                
            conn.commit()
            conn.close()
            
            # Run cleanup to keep DB small and fast
            cleanup_old_data()
            
            return '250 Message accepted for delivery'
        except Exception as e:
            logger.error(f"SMTP error in handle_DATA: {e}", exc_info=True)
            return '500 Internal server error'

# HTML template generator for reading emails
def get_email_reader_html(row):
    import html as html_esc
    import base64
    import datetime
    
    subject = row["subject"] or "(No Subject)"
    from_addr = row["from_addr"] or "unknown"
    address = row["address"]
    received_at_ms = row["received_at"]
    
    date_str = datetime.datetime.fromtimestamp(received_at_ms / 1000).strftime('%Y-%m-%d %H:%M:%S')
    escaped_text = html_esc.escape(row["text"] or "")
    
    if row["html"]:
        b64_html = base64.b64encode(row["html"].encode('utf-8', errors='replace')).decode('utf-8')
        content_element = f"""
            <iframe id="email-frame" sandbox="allow-popups allow-popups-to-escape-sandbox" src="data:text/html;charset=utf-8;base64,{b64_html}"></iframe>
        """
    else:
        content_element = f"""
            <div class="text-content"><pre>{escaped_text}</pre></div>
        """
        
    return f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <title>{html_esc.escape(subject)}</title>
        <style>
            body {{
                font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
                background-color: #121212;
                color: #e0e0e0;
                margin: 0;
                padding: 16px;
            }}
            .container {{
                max-width: 800px;
                margin: 0 auto;
                background-color: #1e1e1e;
                border-radius: 8px;
                box-shadow: 0 4px 6px rgba(0,0,0,0.3);
                overflow: hidden;
                border: 1px solid #2d2d2d;
            }}
            .header {{
                padding: 20px;
                border-bottom: 1px solid #2d2d2d;
                background-color: #1a1a1a;
            }}
            .subject {{
                font-size: 20px;
                font-weight: bold;
                color: #ffffff;
                margin-bottom: 12px;
            }}
            .meta {{
                font-size: 14px;
                color: #aaaaaa;
                line-height: 1.6;
            }}
            .meta span {{
                color: #ffffff;
            }}
            .content {{
                padding: 20px;
                background-color: #1e1e1e;
                min-height: 300px;
            }}
            iframe {{
                width: 100%;
                height: 500px;
                border: none;
                background-color: white;
                border-radius: 4px;
            }}
            .text-content {{
                background-color: #151515;
                padding: 16px;
                border-radius: 4px;
                border: 1px solid #2d2d2d;
                overflow-x: auto;
            }}
            pre {{
                margin: 0;
                white-space: pre-wrap;
                font-family: Consolas, "Liberation Mono", Courier, monospace;
                color: #e0e0e0;
                font-size: 14px;
                line-height: 1.5;
            }}
            .back-btn {{
                display: inline-block;
                margin-bottom: 16px;
                color: #3b82f6;
                text-decoration: none;
                font-size: 14px;
            }}
            .back-btn:hover {{
                text-decoration: underline;
            }}
        </style>
    </head>
    <body>
        <div style="max-width: 800px; margin: 0 auto;">
            <a href="/" class="back-btn">&larr; Back to Inbox</a>
        </div>
        <div class="container">
            <div class="header">
                <div class="subject">{html_esc.escape(subject)}</div>
                <div class="meta">
                    <div>From: <span>{html_esc.escape(from_addr)}</span></div>
                    <div>To: <span>{html_esc.escape(address)}</span></div>
                    <div>Date: <span>{date_str}</span></div>
                </div>
            </div>
            <div class="content">
                {content_element}
            </div>
        </div>
    </body>
    </html>
    """

# Web Interface HTML with Fully Responsive Mobile-first Design, Custom/Existing Email Restore, and Clipboard Fallback
INDEX_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Temp Mail - fast & reliable</title>
    <style>
        :root {
            --bg-color: #121212;
            --panel-bg: #1e1e1e;
            --border-color: #2d2d2d;
            --text-color: #e0e0e0;
            --text-muted: #888888;
            --accent-color: #2563eb;
            --accent-hover: #1d4ed8;
            --success-color: #10b981;
        }
        * {
            box-sizing: border-box;
            margin: 0;
            padding: 0;
        }
        body {
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
            background-color: var(--bg-color);
            color: var(--text-color);
            display: flex;
            flex-direction: column;
            height: 100vh;
            overflow: hidden;
        }
        header {
            background-color: var(--panel-bg);
            border-bottom: 1px solid var(--border-color);
            padding: 12px 16px;
            display: flex;
            flex-direction: column;
            gap: 12px;
            align-items: stretch;
        }
        @media (min-width: 768px) {
            header {
                flex-direction: row;
                padding: 16px 24px;
                justify-content: space-between;
                align-items: center;
                gap: 24px;
            }
        }
        .logo {
            font-size: 20px;
            font-weight: bold;
            color: #ffffff;
            display: flex;
            align-items: center;
            gap: 8px;
        }
        .logo span {
            color: var(--accent-color);
        }
        .email-generator {
            display: flex;
            gap: 8px;
            align-items: center;
            background-color: var(--bg-color);
            padding: 6px 12px;
            border-radius: 8px;
            border: 1px solid var(--border-color);
            width: 100%;
        }
        @media (min-width: 768px) {
            .email-generator {
                max-width: 550px;
            }
        }
        .email-display {
            font-family: monospace;
            font-size: 14px;
            color: #ffffff;
            overflow: hidden;
            text-overflow: ellipsis;
            white-space: nowrap;
            flex-grow: 1;
        }
        @media (min-width: 768px) {
            .email-display {
                font-size: 16px;
            }
        }
        button {
            background-color: var(--accent-color);
            color: white;
            border: none;
            padding: 8px 12px;
            font-size: 13px;
            font-weight: 500;
            border-radius: 6px;
            cursor: pointer;
            transition: background-color 0.2s;
            white-space: nowrap;
        }
        @media (min-width: 768px) {
            button {
                padding: 8px 16px;
                font-size: 14px;
            }
        }
        button:hover {
            background-color: var(--accent-hover);
        }
        button.secondary {
            background-color: transparent;
            border: 1px solid var(--border-color);
            color: var(--text-color);
        }
        button.secondary:hover {
            background-color: rgba(255, 255, 255, 0.05);
        }
        .main-container {
            display: flex;
            flex-grow: 1;
            overflow: hidden;
            position: relative;
        }
        .sidebar {
            width: 100%;
            background-color: var(--panel-bg);
            display: flex;
            flex-direction: column;
            height: 100%;
        }
        @media (min-width: 768px) {
            .sidebar {
                width: 350px;
                border-right: 1px solid var(--border-color);
            }
        }
        .sidebar-header {
            padding: 16px;
            border-bottom: 1px solid var(--border-color);
            display: flex;
            justify-content: space-between;
            align-items: center;
        }
        .sidebar-header h2 {
            font-size: 16px;
            font-weight: 600;
        }
        .msg-list {
            flex-grow: 1;
            overflow-y: auto;
        }
        .msg-item {
            padding: 16px;
            border-bottom: 1px solid var(--border-color);
            cursor: pointer;
            transition: background-color 0.2s;
        }
        .msg-item:hover {
            background-color: rgba(255, 255, 255, 0.02);
        }
        .msg-item.active {
            background-color: rgba(37, 99, 235, 0.1);
            border-left: 4px solid var(--accent-color);
        }
        .msg-item-header {
            display: flex;
            justify-content: space-between;
            margin-bottom: 6px;
            gap: 12px;
        }
        .msg-from {
            font-weight: 600;
            color: #ffffff;
            font-size: 14px;
            overflow: hidden;
            text-overflow: ellipsis;
            white-space: nowrap;
        }
        .msg-time {
            font-size: 12px;
            color: var(--text-muted);
            white-space: nowrap;
        }
        .msg-subject {
            font-size: 13px;
            color: var(--text-color);
            overflow: hidden;
            text-overflow: ellipsis;
            white-space: nowrap;
        }
        .empty-inbox {
            display: flex;
            flex-direction: column;
            align-items: center;
            justify-content: center;
            height: 100%;
            color: var(--text-muted);
            text-align: center;
            padding: 24px;
        }
        .empty-inbox svg {
            margin-bottom: 16px;
            color: var(--border-color);
        }
        .preview-pane {
            display: none;
            flex-direction: column;
            height: 100%;
            width: 100%;
            background-color: var(--bg-color);
            position: absolute;
            top: 0;
            left: 0;
            z-index: 10;
        }
        @media (min-width: 768px) {
            .preview-pane {
                display: flex;
                position: static;
                flex-grow: 1;
                z-index: 1;
                width: auto;
            }
        }
        /* Mobile Switch View State */
        .main-container.show-preview .preview-pane {
            display: flex;
        }
        .main-container.show-preview .sidebar {
            display: none;
        }
        @media (min-width: 768px) {
            .main-container.show-preview .sidebar {
                display: flex;
            }
        }
        .preview-header {
            background-color: var(--panel-bg);
            padding: 16px;
            border-bottom: 1px solid var(--border-color);
        }
        @media (min-width: 768px) {
            .preview-header {
                padding: 20px;
            }
        }
        .preview-mobile-nav {
            display: flex;
            align-items: center;
            margin-bottom: 12px;
        }
        @media (min-width: 768px) {
            .preview-mobile-nav {
                display: none;
            }
        }
        .back-to-list-btn {
            background: none;
            border: none;
            color: var(--accent-color);
            display: flex;
            align-items: center;
            gap: 4px;
            padding: 4px 0;
            font-size: 14px;
            cursor: pointer;
            font-weight: 500;
        }
        .back-to-list-btn:hover {
            color: var(--accent-hover);
        }
        .preview-subject {
            font-size: 18px;
            font-weight: bold;
            color: #ffffff;
            margin-bottom: 12px;
            line-height: 1.4;
        }
        @media (min-width: 768px) {
            .preview-subject {
                font-size: 22px;
            }
        }
        .preview-meta {
            font-size: 13px;
            color: var(--text-muted);
            line-height: 1.6;
        }
        @media (min-width: 768px) {
            .preview-meta {
                font-size: 14px;
            }
        }
        .preview-meta span {
            color: #ffffff;
        }
        .preview-body {
            flex-grow: 1;
            padding: 16px;
            overflow-y: auto;
            background-color: var(--bg-color);
            display: flex;
            flex-direction: column;
        }
        @media (min-width: 768px) {
            .preview-body {
                padding: 24px;
            }
        }
        .preview-iframe {
            width: 100%;
            flex-grow: 1;
            min-height: 400px;
            border: none;
            background-color: white;
            border-radius: 8px;
        }
        .preview-text {
            background-color: var(--panel-bg);
            padding: 16px;
            border-radius: 8px;
            border: 1px solid var(--border-color);
            white-space: pre-wrap;
            font-family: Consolas, monospace;
            font-size: 13px;
            line-height: 1.5;
            color: var(--text-color);
            overflow-x: auto;
        }
        @media (min-width: 768px) {
            .preview-text {
                padding: 20px;
                font-size: 14px;
            }
        }
        .toast {
            position: fixed;
            bottom: 24px;
            right: 24px;
            background-color: var(--success-color);
            color: white;
            padding: 12px 24px;
            border-radius: 8px;
            box-shadow: 0 4px 12px rgba(0,0,0,0.5);
            transform: translateY(100px);
            opacity: 0;
            transition: transform 0.3s, opacity 0.3s;
            font-weight: 500;
            z-index: 1000;
        }
        .toast.show {
            transform: translateY(0);
            opacity: 1;
        }
    </style>
</head>
<body>
    <header>
        <div class="logo">
            <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 4h16c1.1 0 2 .9 2 2v12c0 1.1-.9 2-2 2H4c-1.1 0-2-.9-2-2V6c0-1.1.9-2 2-2z"></path><polyline points="22,6 12,13 2,6"></polyline></svg>
            Temp<span>Mail</span>
        </div>
        <div class="email-generator" id="generator-container">
            <!-- Normal Mode View -->
            <div id="normal-generator-view" style="display: flex; align-items: center; gap: 8px; width: 100%;">
                <div class="email-display" id="email-address">Loading temporary email...</div>
                <button onclick="copyEmail()">Copy</button>
                <button class="secondary" onclick="generateNewEmail()" title="Generate a brand new address">New</button>
                <button class="secondary" onclick="toggleEditAddress(true)" title="Type or restore an existing address">Load</button>
            </div>
            <!-- Load/Edit Address View -->
            <div id="edit-generator-view" style="display: none; align-items: center; gap: 8px; width: 100%;">
                <input type="email" id="custom-email-input" placeholder="Type email prefix or full address..." style="
                    background-color: var(--bg-color);
                    border: 1px solid var(--border-color);
                    color: #ffffff;
                    padding: 8px 12px;
                    border-radius: 6px;
                    font-family: monospace;
                    font-size: 14px;
                    flex-grow: 1;
                    width: 100%;
                    outline: none;
                " onkeydown="if(event.key === 'Enter') saveCustomEmail()">
                <button onclick="saveCustomEmail()">Save</button>
                <button class="secondary" onclick="toggleEditAddress(false)">Cancel</button>
            </div>
        </div>
    </header>

    <div class="main-container">
        <div class="sidebar">
            <div class="sidebar-header">
                <h2>Inbox</h2>
                <button class="secondary" style="padding: 4px 8px; font-size: 12px;" onclick="refreshInbox()">Refresh</button>
            </div>
            <div class="msg-list" id="msg-list">
                <div class="empty-inbox">
                    <svg width="48" height="48" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M4 4h16c1.1 0 2 .9 2 2v12c0 1.1-.9 2-2 2H4c-1.1 0-2-.9-2-2V6c0-1.1.9-2 2-2z"></path><polyline points="22,6 12,13 2,6"></polyline></svg>
                    <p>Your inbox is empty</p>
                    <p style="font-size: 12px; margin-top: 8px;">Waiting for incoming emails...</p>
                </div>
            </div>
        </div>
        <div class="preview-pane" id="preview-pane">
            <div class="empty-inbox">
                <p>Select an email to read</p>
            </div>
        </div>
    </div>

    <div class="toast" id="toast">Email copied to clipboard!</div>

    <script>
        let currentEmail = localStorage.getItem('temp_email') || '';
        let pollingInterval = null;
        let messagesList = [];

        async function init() {
            if (!currentEmail) {
                await generateNewEmail();
            } else {
                document.getElementById('email-address').textContent = currentEmail;
                refreshInbox();
            }
            startPolling();
        }

        async function generateNewEmail() {
            try {
                const res = await fetch('/create', { method: 'POST' });
                const data = await res.json();
                currentEmail = data.email;
                localStorage.setItem('temp_email', currentEmail);
                document.getElementById('email-address').textContent = currentEmail;
                
                // Reset UI view mode to list on desktop/mobile
                backToList();
                
                document.getElementById('preview-pane').innerHTML = '<div class="empty-inbox"><p>Select an email to read</p></div>';
                refreshInbox();
            } catch (err) {
                console.error("Error creating email:", err);
                document.getElementById('email-address').textContent = "Error generating email. Try again.";
            }
        }

        // Toggle load existing address view
        function toggleEditAddress(show) {
            const normalView = document.getElementById('normal-generator-view');
            const editView = document.getElementById('edit-generator-view');
            const customInput = document.getElementById('custom-email-input');
            
            if (show) {
                normalView.style.display = 'none';
                editView.style.display = 'flex';
                customInput.value = currentEmail;
                customInput.focus();
                customInput.select();
            } else {
                normalView.style.display = 'flex';
                editView.style.display = 'none';
            }
        }

        // Save customized or restored address
        async function saveCustomEmail() {
            let emailVal = document.getElementById('custom-email-input').value.trim().toLowerCase();
            if (!emailVal) return;
            
            // If they just typed a prefix (no domain), append the default domain
            if (!emailVal.includes('@')) {
                emailVal = emailVal + '@' + 'mostafa.lu';
            }
            
            currentEmail = emailVal;
            localStorage.setItem('temp_email', currentEmail);
            document.getElementById('email-address').textContent = currentEmail;
            
            // Reset preview pane and refresh inbox list
            backToList();
            document.getElementById('preview-pane').innerHTML = '<div class="empty-inbox"><p>Select an email to read</p></div>';
            await refreshInbox();
            
            toggleEditAddress(false);
            showToast("Email address loaded successfully!");
        }

        // Fully compatible Clipboard copy supporting unsecure origins (HTTP) and mobile
        function copyEmail() {
            if (!currentEmail) return;
            copyTextToClipboard(currentEmail);
        }

        function copyTextToClipboard(text) {
            if (!text) return;
            if (navigator.clipboard && navigator.clipboard.writeText) {
                navigator.clipboard.writeText(text).then(() => {
                    showToast("Email copied to clipboard!");
                }).catch(err => {
                    fallbackCopyTextToClipboard(text);
                });
            } else {
                fallbackCopyTextToClipboard(text);
            }
        }

        function fallbackCopyTextToClipboard(text) {
            const textArea = document.createElement("textarea");
            textArea.value = text;
            
            // Keep completely off-screen and static
            textArea.style.position = "fixed";
            textArea.style.top = "0";
            textArea.style.left = "0";
            textArea.style.opacity = "0";
            textArea.style.pointerEvents = "none";

            document.body.appendChild(textArea);
            textArea.focus();
            textArea.select();

            try {
                const successful = document.execCommand('copy');
                if (successful) {
                    showToast("Email copied to clipboard!");
                } else {
                    showToast("Failed to copy email.");
                }
            } catch (err) {
                console.error('Fallback copy failed', err);
                showToast("Failed to copy email.");
            }

            document.body.removeChild(textArea);
        }

        function showToast(msg) {
            const toast = document.getElementById('toast');
            toast.textContent = msg;
            toast.classList.add('show');
            setTimeout(() => {
                toast.classList.remove('show');
            }, 3000);
        }

        async function refreshInbox() {
            if (!currentEmail) return;
            try {
                const res = await fetch(`/messages?address=${encodeURIComponent(currentEmail)}`);
                const data = await res.json();
                messagesList = data.messages || [];
                renderMessageList();
            } catch (err) {
                console.error("Error fetching messages:", err);
            }
        }

        function renderMessageList() {
            const listContainer = document.getElementById('msg-list');
            if (messagesList.length === 0) {
                listContainer.innerHTML = `
                    <div class="empty-inbox">
                        <svg width="48" height="48" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M4 4h16c1.1 0 2 .9 2 2v12c0 1.1-.9 2-2 2H4c-1.1 0-2-.9-2-2V6c0-1.1.9-2 2-2z"></path><polyline points="22,6 12,13 2,6"></polyline></svg>
                        <p>Your inbox is empty</p>
                        <p style="font-size: 12px; margin-top: 8px;">Waiting for incoming emails...</p>
                    </div>
                `;
                return;
            }

            // Remember which one was active
            const activeId = document.querySelector('.msg-item.active')?.id?.replace('msg-item-', '') || '';

            let html = '';
            messagesList.forEach(msg => {
                const date = new Date(msg.received_at);
                const timeStr = date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
                const activeClass = (msg.id === activeId) ? 'active' : '';
                html += `
                    <div class="msg-item ${activeClass}" id="msg-item-${msg.id}" onclick="viewMessage('${msg.id}')">
                        <div class="msg-item-header">
                            <span class="msg-from">${escapeHtml(msg.from_addr)}</span>
                            <span class="msg-time">${timeStr}</span>
                        </div>
                        <div class="msg-subject">${escapeHtml(msg.subject || '(No Subject)')}</div>
                    </div>
                `;
            });
            listContainer.innerHTML = html;
        }

        async function viewMessage(id) {
            // Manage active classes
            document.querySelectorAll('.msg-item').forEach(el => el.classList.remove('active'));
            const activeEl = document.getElementById(`msg-item-${id}`);
            if (activeEl) activeEl.classList.add('active');

            // Toggle viewport switch state to show preview
            const container = document.querySelector('.main-container');
            container.classList.add('show-preview');

            const previewPane = document.getElementById('preview-pane');
            previewPane.innerHTML = `
                <div class="preview-header">
                    <div class="preview-mobile-nav">
                        <button class="back-to-list-btn" onclick="backToList()">&larr; Back to Inbox</button>
                    </div>
                    <div class="empty-inbox"><p>Loading message...</p></div>
                </div>
            `;

            try {
                const res = await fetch(`/message/${id}?format=json`);
                const msg = await res.json();
                
                const date = new Date(msg.received_at);
                const dateStr = date.toLocaleString();
                
                let bodyHtml = '';
                if (msg.html) {
                    const b64 = btoa(unescape(encodeURIComponent(msg.html)));
                    bodyHtml = `<iframe class="preview-iframe" sandbox="allow-popups allow-popups-to-escape-sandbox" src="data:text/html;charset=utf-8;base64,${b64}"></iframe>`;
                } else {
                    bodyHtml = `<div class="preview-text">${escapeHtml(msg.text || '')}</div>`;
                }

                previewPane.innerHTML = `
                    <div class="preview-header">
                        <div class="preview-mobile-nav">
                            <button class="back-to-list-btn" onclick="backToList()">&larr; Back to Inbox</button>
                        </div>
                        <div class="preview-subject">${escapeHtml(msg.subject || '(No Subject)')}</div>
                        <div class="preview-meta">
                            <div>From: <span>${escapeHtml(msg.from_addr)}</span></div>
                            <div>To: <span>${escapeHtml(msg.address)}</span></div>
                            <div>Date: <span>${dateStr}</span></div>
                        </div>
                    </div>
                    <div class="preview-body">
                        ${bodyHtml}
                    </div>
                `;
            } catch (err) {
                previewPane.innerHTML = `
                    <div class="preview-header">
                        <div class="preview-mobile-nav">
                            <button class="back-to-list-btn" onclick="backToList()">&larr; Back to Inbox</button>
                        </div>
                        <div class="empty-inbox"><p style="color: #ef4444;">Error loading message</p></div>
                    </div>
                `;
                console.error("Error loading message detail:", err);
            }
        }

        function backToList() {
            const container = document.querySelector('.main-container');
            container.classList.remove('show-preview');
            document.querySelectorAll('.msg-item').forEach(el => el.classList.remove('active'));
        }

        function startPolling() {
            if (pollingInterval) clearInterval(pollingInterval);
            pollingInterval = setInterval(refreshInbox, 5000);
        }

        function escapeHtml(str) {
            if (!str) return '';
            return str.replace(/&/g, '&amp;')
                      .replace(/</g, '&lt;')
                      .replace(/>/g, '&gt;')
                      .replace(/"/g, '&quot;')
                      .replace(/'/g, '&#039;');
        }

        window.onload = init;
    </script>
</body>
</html>
"""

# Web server initialization
app = FastAPI(title="Temp Mail API Server")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.get("/", response_class=HTMLResponse)
async def read_index():
    return HTMLResponse(content=INDEX_HTML)

@app.post("/create")
async def create_email(request: Request):
    email_address = generate_random_address(DEFAULT_DOMAIN)
    
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("""
        INSERT OR IGNORE INTO emails (address, created_at)
        VALUES (?, ?)
    """, (email_address, int(time.time() * 1000)))
    conn.commit()
    conn.close()
    
    logger.info(f"API: Created temporary email address: {email_address}")
    return {"email": email_address}

@app.get("/messages")
async def get_messages(address: str = Query(..., description="The email address to fetch messages for")):
    address = address.strip().lower()
    
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("""
        SELECT id, address, from_addr, subject, received_at 
        FROM messages 
        WHERE address = ? 
        ORDER BY received_at DESC
    """, (address,))
    rows = cursor.fetchall()
    conn.close()
    
    messages = []
    for r in rows:
        messages.append({
            "id": r["id"],
            "address": r["address"],
            "from_addr": r["from_addr"],
            "subject": r["subject"],
            "received_at": r["received_at"]
        })
        
    return {"messages": messages}

@app.get("/message/{msg_id}")
async def get_message(msg_id: str, request: Request, format: str = None):
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("""
        SELECT id, address, from_addr, subject, text, html, received_at 
        FROM messages 
        WHERE id = ?
    """, (msg_id,))
    row = cursor.fetchone()
    conn.close()
    
    if not row:
        raise HTTPException(status_code=404, detail="Message not found")
        
    accept_header = request.headers.get("accept", "")
    is_browser = "text/html" in accept_header
    
    if format == "html" or (is_browser and format != "json"):
        html_content = get_email_reader_html(row)
        return HTMLResponse(content=html_content)
        
    return {
        "id": row["id"],
        "address": row["address"],
        "from_addr": row["from_addr"],
        "subject": row["subject"],
        "text": row["text"] or "",
        "html": row["html"] or "",
        "received_at": row["received_at"]
    }

# Startup and shutdown lifecycles
def run_smtp_server():
    handler = TempMailSMTPHandler()
    # Controller runs SMTP in a background thread with its own loop
    controller = Controller(handler, hostname='0.0.0.0', port=SMTP_PORT)
    controller.start()
    logger.info(f"SMTP server started and listening on 0.0.0.0:{SMTP_PORT}")
    return controller

if __name__ == "__main__":
    init_db()
    
    # Start SMTP server
    smtp_controller = run_smtp_server()
    
    try:
        # Start Web API server
        logger.info(f"Starting API server on 0.0.0.0:{API_PORT}")
        uvicorn.run(app, host="0.0.0.0", port=API_PORT, log_level="info")
    finally:
        logger.info("Stopping SMTP server...")
        smtp_controller.stop()
