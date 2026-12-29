"""Each external action needs a separate deployment grant. Telegram cannot grant one."""

import os

FLAGS = {
    "online": "PILOT_READ_ALLOWED",
    "read": "PILOT_READ_ALLOWED",
    "raise": "PILOT_RAISE_ALLOWED",
    "sleep": "PILOT_SLEEP_LOTS_ALLOWED",
    "review": "PILOT_REVIEW_REPLIES_ALLOWED",
    "reminder": "PILOT_BUYER_MESSAGES_ALLOWED",
    "support": "PILOT_SUPPORT_TICKETS_ALLOWED",
    "delivery": "PILOT_DELIVERY_ALLOWED",
    "payout": "PILOT_READ_ALLOWED",
}


def permitted(action):
    return action in FLAGS and os.getenv(FLAGS["read"]) == "1" and os.getenv(FLAGS[action]) == "1"
