"""
Voice Agent Platform — Model Registry

Imports all SQLAlchemy models so they're registered with Base.metadata.
This ensures Alembic can detect all tables for auto-generation.
"""

from app.models.account import Account
from app.models.admin_user import AdminUser
from app.models.agent import Agent
from app.models.channel_setting import ChannelSetting
from app.models.chase_policy import ChasePolicy
from app.models.conversation_log import ConversationLog
from app.models.customer import Customer
from app.models.daily_analytics import DailyAnalytics
from app.models.delivery import Delivery
from app.models.invoice import Invoice
from app.models.occurrence import Occurrence
from app.models.order_event import OrderEvent
from app.models.person import Person
from app.models.reminder import Reminder
from app.models.sales import (
    SalesAttentionEvent,
    SalesCampaign,
    SalesCampaignTouch,
    SalesEscalation,
    SalesLead,
    SalesLeadActivity,
    SalesNote,
    SalesContact,
    SalesConversation,
    SalesKnowledge,
    SalesMedia,
    SalesMessage,
    SalesOffer,
    SalesOffering,
    SalesSavedMessage,
    SalesSettings,
)
from app.models.sales_automation import (
    SalesBroadcast,
    SalesBroadcastRecipient,
    SalesConsentEvent,
    SalesFollowup,
    SalesFollowupRule,
    SalesTemplate,
)
from app.models.sub_tenant import SubTenant
from app.models.tenant_tool import TenantTool
from app.models.whatsapp_template_status import WhatsAppTemplateStatus, WhatsAppTemplateSync

__all__ = [
    "SalesBroadcast",
    "SalesBroadcastRecipient",
    "SalesConsentEvent",
    "SalesFollowup",
    "SalesFollowupRule",
    "SalesTemplate",
    "Account",
    "SubTenant",
    "TenantTool",
    "AdminUser",
    "ConversationLog",
    "OrderEvent",
    "DailyAnalytics",
    # ---- Reminder engine ----
    "Agent",
    "Person",
    "Reminder",
    "Occurrence",
    "Delivery",
    "ChannelSetting",
    # ---- Vasool ----
    "Customer",
    "Invoice",
    "ChasePolicy",
    # ---- WhatsApp ----
    "WhatsAppTemplateStatus",
    "WhatsAppTemplateSync",
    # ---- Sales Assistant ----
    "SalesSettings",
    "SalesContact",
    "SalesConversation",
    "SalesMessage",
    "SalesOffering",
    "SalesKnowledge",
    "SalesOffer",
    "SalesMedia",
    "SalesSavedMessage",
    "SalesCampaign",
    "SalesCampaignTouch",
    "SalesAttentionEvent",
    "SalesLead",
    "SalesLeadActivity",
    "SalesEscalation",
    "SalesNote",
]
