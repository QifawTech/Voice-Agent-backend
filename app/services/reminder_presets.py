"""
Voice Agent Platform — Reminder presets (the use-case catalogue)

The problem: the brief lists about two hundred things people want reminding
about, and building a screen, a table or a code path for each one is how a
reminder product turns into a pile of special cases.

The fix: a preset is only a set of defaults for the one universal reminder.
"Passport" is category=documents, intent=renew, schedule=expiry, warnings at
nine, three and one month. "Electricity bill" is bills / pay / monthly with a
follow-up three and seven days late. Picking a preset fills the form; the user
can change anything; the engine never knows a preset was used.

Adding a use case is adding one line here. No migration, no new endpoint, no
new template. A use case that fits no preset is a custom reminder.

Every preset is checked by test_reminder_intents.py: it must validate, and it
must generate real moments.
"""

import re
from dataclasses import asdict, dataclass, field, replace

from app.services.reminder_intents import INTENTS

DAILY = "FREQ=DAILY"
WEEKLY = "FREQ=WEEKLY;BYDAY=SU"
MONTHLY = "FREQ=MONTHLY;BYMONTHDAY=5"
QUARTERLY = "FREQ=MONTHLY;INTERVAL=3;BYMONTHDAY=15"
HALF_YEARLY = "FREQ=MONTHLY;INTERVAL=6;BYMONTHDAY=1"
YEARLY = "FREQ=YEARLY"
TWICE_DAILY = "FREQ=DAILY;BYHOUR=8,20;BYMINUTE=0"
EVERY_2_HOURS = "FREQ=DAILY;BYHOUR=8,10,12,14,16,18,20;BYMINUTE=0"

# The usual warning ladder for documents: nine months, three, one, the day.
DOC_WARN = (270, 90, 30, 0)
SHORT_WARN = (30, 7, 0)


@dataclass(frozen=True)
class Preset:
    id: str
    label: str
    category: str
    intent: str
    schedule_kind: str
    rrule: str | None = None
    warn_before_days: tuple[int, ...] = ()
    follow_up_days: tuple[int, ...] = ()
    lead_minutes: int = 0
    time_of_day: str = "09:00"
    keywords: str = ""
    reason: str | None = None
    fields: tuple[str, ...] = field(default=())
    # The default reason in Tamil, shown when the person reads Tamil.
    reason_ta: str | None = None

    def to_dict(self) -> dict:
        data = asdict(self)
        data["fields"] = list(INTENTS[self.intent].fields)
        data["needs_answer"] = INTENTS[self.intent].needs_answer
        data["allows_overdue"] = INTENTS[self.intent].allows_overdue
        return data


def _p(id, label, category, intent, kind, rrule=None, warn=(), follow=(), lead=0,
       at="09:00", kw="", reason=None) -> Preset:
    return Preset(id, label, category, intent, kind, rrule, tuple(warn), tuple(follow),
                  lead, at, kw, reason)


PRESETS: tuple[Preset, ...] = (
    # ---------------- Personal and daily
    _p("wake_up", "Wake up", "personal", "do", "repeating", DAILY, at="06:00", kw="alarm morning"),
    _p("drink_water", "Drink water", "personal", "do", "repeating", EVERY_2_HOURS, kw="hydrate"),
    _p("exercise", "Exercise / gym", "personal", "do", "repeating", DAILY, at="06:30", kw="workout gym"),
    _p("walking", "Walk", "personal", "do", "repeating", DAILY, at="17:30"),
    _p("meditation", "Meditate", "personal", "do", "repeating", DAILY, at="06:15"),
    _p("prayer", "Prayer", "personal", "do", "repeating", DAILY, at="05:30", kw="pooja namaz"),
    _p("reading", "Read", "personal", "do", "repeating", DAILY, at="21:00", kw="book"),
    _p("sleep_on_time", "Sleep on time", "personal", "do", "repeating", DAILY, at="22:30", kw="bedtime"),
    _p("grocery_shopping", "Grocery shopping", "personal", "do", "once", follow=(1,), kw="vegetables"),
    _p("laundry", "Laundry", "personal", "do", "repeating", WEEKLY, kw="washing clothes"),
    _p("haircut", "Haircut", "personal", "service", "repeating", "FREQ=MONTHLY;BYMONTHDAY=1", warn=(3,), kw="salon barber"),
    _p("personal_appointment", "Personal appointment", "personal", "attend", "once", warn=(1,), lead=60),
    _p("habit", "Habit", "personal", "do", "repeating", DAILY, kw="streak track"),
    _p("screen_break", "Screen break", "personal", "do", "repeating", EVERY_2_HOURS, kw="eyes posture"),
    _p("journaling", "Journal", "personal", "do", "repeating", DAILY, at="21:30", kw="diary"),
    _p("custom_daily", "Custom daily task", "personal", "custom", "repeating", DAILY),
    _p("custom_once", "Custom reminder (date and time)", "personal", "custom", "once", kw="anything note"),

    # ---------------- Health and medical
    _p("medicine", "Medicine", "medicine", "take", "repeating", DAILY, at="21:00", kw="tablet pill dose"),
    _p("medicine_twice", "Medicine, twice a day", "medicine", "take", "repeating", TWICE_DAILY, kw="tablet pill"),
    _p("insulin", "Insulin", "medicine", "take", "repeating", TWICE_DAILY, kw="diabetes injection"),
    _p("blood_sugar", "Blood sugar check", "health", "do", "repeating", DAILY, at="07:00", kw="glucose diabetes"),
    _p("blood_pressure", "Blood pressure check", "health", "do", "repeating", DAILY, at="08:00", kw="bp"),
    _p("doctor_appointment", "Doctor appointment", "health", "attend", "once", warn=(1,), lead=60, kw="clinic hospital"),
    _p("health_checkup", "Health checkup", "health", "health_check", "repeating", YEARLY, warn=(14,), follow=(7, 30), kw="master checkup"),
    _p("medicine_refill", "Medicine refill", "medicine", "refill", "repeating", "FREQ=MONTHLY;BYMONTHDAY=25", warn=(3,), follow=(1, 3), kw="pharmacy"),
    _p("vaccination", "Vaccination", "health", "health_check", "expiry", warn=(7, 1, 0), follow=(3, 7), kw="vaccine shot"),
    _p("dental_appointment", "Dental appointment", "health", "attend", "once", warn=(1,), lead=60, kw="dentist"),
    _p("dental_checkup", "Dental checkup", "health", "health_check", "repeating", HALF_YEARLY, warn=(7,), follow=(14,), kw="dentist"),
    _p("eye_checkup", "Eye checkup", "health", "health_check", "repeating", YEARLY, warn=(14,), follow=(30,), kw="optician"),
    _p("physiotherapy", "Physiotherapy session", "health", "attend", "repeating", "FREQ=WEEKLY;BYDAY=MO,WE,FR", lead=60, kw="physio"),
    _p("medical_test", "Medical test", "health", "attend", "once", warn=(1,), lead=60, kw="lab blood test scan"),
    _p("followup_consultation", "Follow-up consultation", "health", "health_check", "expiry", warn=(7, 1, 0), follow=(3,)),
    _p("report_collection", "Collect medical report", "health", "do", "once", follow=(1, 3), kw="lab report"),
    _p("medicine_expiry", "Medicine expiry", "medicine", "expire", "expiry", warn=SHORT_WARN),
    _p("health_insurance", "Health insurance renewal", "health", "renew", "expiry", warn=(30, 7, 0), follow=(1, 7)),

    # ---------------- Bills and household
    _p("electricity_bill", "Electricity bill", "bills", "pay", "repeating", MONTHLY, warn=(2,), follow=(3, 7), kw="eb power current"),
    _p("water_bill", "Water bill", "bills", "pay", "repeating", MONTHLY, warn=(2,), follow=(3, 7)),
    _p("gas_bill", "Gas bill", "bills", "pay", "repeating", MONTHLY, warn=(2,), follow=(3, 7), kw="piped gas"),
    _p("internet_bill", "Internet bill", "bills", "pay", "repeating", MONTHLY, warn=(2,), follow=(3, 7), kw="broadband wifi"),
    _p("mobile_recharge", "Mobile recharge", "bills", "pay", "repeating", "FREQ=MONTHLY;BYMONTHDAY=20", warn=(2,), kw="prepaid"),
    _p("dth_recharge", "DTH recharge", "bills", "pay", "repeating", "FREQ=MONTHLY;BYMONTHDAY=20", warn=(2,), kw="tv dish"),
    _p("house_rent", "House rent", "bills", "pay", "repeating", "FREQ=MONTHLY;BYMONTHDAY=1", warn=(2,), follow=(3, 7), kw="rent landlord"),
    _p("apartment_maintenance", "Apartment maintenance", "bills", "pay", "repeating", MONTHLY, warn=(2,), follow=(5,), kw="association"),
    _p("property_tax", "Property tax", "bills", "pay", "expiry", warn=(30, 7, 0), follow=(7,)),
    _p("domestic_worker_salary", "Domestic worker salary", "bills", "pay", "repeating", "FREQ=MONTHLY;BYMONTHDAY=1", follow=(2,), kw="maid cook driver"),
    _p("newspaper", "Newspaper payment", "bills", "pay", "repeating", "FREQ=MONTHLY;BYMONTHDAY=1", follow=(3,)),
    _p("school_transport_fee", "School transport fee", "bills", "pay", "repeating", MONTHLY, warn=(3,), follow=(3,), kw="van bus"),
    _p("credit_card_bill", "Credit card bill", "bills", "pay", "repeating", "FREQ=MONTHLY;BYMONTHDAY=18", warn=(5, 1), follow=(1, 3)),
    _p("postpaid_bill", "Postpaid bill", "bills", "pay", "repeating", MONTHLY, warn=(2,), follow=(3,)),

    # ---------------- Financial commitments
    _p("loan_emi", "Loan EMI", "finance", "pay", "repeating", MONTHLY, warn=(3,), follow=(1, 3), kw="home education personal emi"),
    _p("loan_emi_auto", "Loan EMI (auto-debit)", "finance", "auto_debit", "repeating", MONTHLY, warn=(2,), kw="nach mandate"),
    _p("vehicle_loan_emi", "Vehicle loan EMI", "vehicle", "pay", "repeating", MONTHLY, warn=(3,), follow=(1, 3), kw="car bike emi"),
    _p("gold_loan", "Gold loan repayment", "finance", "pay", "expiry", warn=(30, 7, 0), follow=(3, 7)),
    _p("repay_borrowed", "Repay borrowed money", "finance", "pay", "once", warn=(3,), follow=(3, 7), kw="return loan friend"),
    _p("money_lent", "Money lent to someone", "finance", "follow_up", "once", follow=(3, 7, 14), kw="owed collect friend"),
    _p("sip", "SIP debit", "finance", "auto_debit", "repeating", MONTHLY, warn=(2,), kw="mutual fund"),
    _p("recurring_deposit", "Recurring deposit", "finance", "auto_debit", "repeating", MONTHLY, warn=(2,), kw="rd"),
    _p("fd_maturity", "Fixed deposit maturity", "finance", "mature", "expiry", warn=(30, 7, 0), kw="fd matures"),
    _p("savings", "Savings contribution", "finance", "do", "repeating", MONTHLY),
    _p("income_tax_filing", "Income tax filing", "finance", "submit", "expiry", warn=(30, 7, 1, 0), follow=(1, 3), kw="itr"),
    _p("advance_tax", "Advance tax", "finance", "pay", "repeating", "FREQ=YEARLY;BYMONTH=6,9,12,3;BYMONTHDAY=15", warn=(7,), follow=(1,)),
    _p("insurance_premium", "Insurance premium", "finance", "pay", "repeating", YEARLY, warn=(15, 3), follow=(3, 7), kw="lic policy"),
    _p("budget_review", "Budget review", "finance", "do", "repeating", "FREQ=MONTHLY;BYMONTHDAY=1"),

    # ---------------- Documents and renewals
    _p("passport", "Passport renewal", "documents", "renew", "expiry", warn=DOC_WARN, follow=(7, 30)),
    _p("visa", "Visa expiry", "documents", "renew", "expiry", warn=(90, 30, 7, 0), follow=(1,)),
    _p("driving_licence", "Driving licence renewal", "documents", "renew", "expiry", warn=(60, 30, 7, 0), follow=(7,), kw="dl"),
    _p("vehicle_insurance", "Vehicle insurance renewal", "vehicle", "renew", "expiry", warn=(30, 7, 1, 0), follow=(1, 3)),
    _p("life_insurance", "Life insurance renewal", "finance", "renew", "expiry", warn=(30, 7, 0), follow=(3, 7)),
    _p("pollution_certificate", "Pollution certificate (PUC)", "vehicle", "renew", "expiry", warn=(15, 3, 0), follow=(3,), kw="puc emission"),
    _p("fitness_certificate", "Vehicle fitness certificate", "vehicle", "renew", "expiry", warn=(30, 7, 0), follow=(7,)),
    _p("rental_agreement", "Rental agreement renewal", "documents", "renew", "expiry", warn=(60, 30, 0), follow=(7,), kw="lease"),
    _p("work_permit", "Work permit renewal", "documents", "renew", "expiry", warn=(90, 30, 0), follow=(7,)),
    _p("certification", "Professional certification renewal", "career", "renew", "expiry", warn=(60, 14, 0), follow=(7,)),
    _p("digital_signature", "Digital signature certificate", "business", "renew", "expiry", warn=(30, 7, 0), follow=(3,), kw="dsc"),
    _p("trade_licence", "Trade licence renewal", "business", "renew", "expiry", warn=(60, 30, 0), follow=(7,)),
    _p("membership", "Membership renewal", "personal", "renew", "expiry", warn=(14, 0), follow=(7,), kw="club"),
    _p("warranty_expiry", "Product warranty ends", "shopping", "expire", "expiry", warn=(30, 7, 0)),
    _p("amc", "Annual maintenance contract", "home", "renew", "expiry", warn=(30, 7, 0), follow=(7,), kw="amc"),

    # ---------------- Subscriptions and digital services
    _p("subscription_autorenew", "Subscription renews (auto-debit)", "subscriptions", "auto_debit", "repeating", MONTHLY, warn=(3,), kw="ott netflix spotify ai saas cloud"),
    _p("subscription_cancel", "Subscription cancellation deadline", "subscriptions", "cancel", "expiry", warn=(3, 1, 0), kw="cancel before renewal"),
    _p("domain_renewal", "Domain renewal", "subscriptions", "renew", "expiry", warn=(30, 7, 1, 0), follow=(1,)),
    _p("hosting_renewal", "Website hosting renewal", "subscriptions", "renew", "expiry", warn=(30, 7, 0), follow=(1,)),
    _p("free_trial", "Free trial ends", "subscriptions", "cancel", "expiry", warn=(2, 0), kw="trial"),
    _p("gym_membership", "Gym membership renewal", "subscriptions", "renew", "expiry", warn=(7, 0), follow=(3,)),
    _p("online_course", "Finish online course", "education", "submit", "expiry", warn=(14, 3, 0), follow=(3,)),
    _p("auto_debit", "Upcoming auto-debit", "finance", "auto_debit", "once", warn=(2,), kw="debit mandate"),

    # ---------------- Family and relationships
    _p("birthday", "Birthday", "family", "celebrate", "repeating", YEARLY, warn=(3,), kw="bday"),
    _p("anniversary", "Wedding anniversary", "family", "celebrate", "repeating", YEARLY, warn=(7, 1)),
    _p("parents_medicine", "Parent's medicine", "family", "take", "repeating", DAILY, at="21:00", kw="amma appa mother father"),
    _p("parents_appointment", "Parent's appointment", "family", "attend", "once", warn=(1,), lead=60),
    _p("call_family", "Call family", "family", "do", "repeating", WEEKLY, at="19:00", kw="phone"),
    _p("child_vaccination", "Child's vaccination", "family", "health_check", "expiry", warn=(7, 1, 0), follow=(3, 7)),
    _p("school_fees", "School fees", "family", "pay", "expiry", warn=(14, 3, 0), follow=(3, 7)),
    _p("ptm", "Parent-teacher meeting", "family", "attend", "once", warn=(1,), lead=60, kw="ptm"),
    _p("school_pickup", "School pickup", "family", "do", "repeating", "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR", at="15:15"),
    _p("family_function", "Family function", "family", "attend", "once", warn=(7, 1), lead=120, kw="wedding event"),
    _p("gift_purchase", "Buy a gift", "family", "submit", "expiry", warn=(7, 2, 0)),
    _p("pet_feeding", "Feed the pet", "family", "do", "repeating", TWICE_DAILY, kw="dog cat"),
    _p("pet_vaccination", "Pet vaccination", "family", "health_check", "expiry", warn=(7, 1, 0), follow=(3, 7), kw="vet"),
    _p("pet_grooming", "Pet grooming", "family", "service", "repeating", "FREQ=MONTHLY;BYMONTHDAY=10", warn=(2,)),

    # ---------------- Home maintenance
    _p("ac_service", "AC servicing", "home", "service", "repeating", HALF_YEARLY, warn=(7,), follow=(14,)),
    _p("water_purifier_filter", "Water purifier filter", "home", "service", "repeating", HALF_YEARLY, warn=(7,), follow=(14,), kw="ro filter"),
    _p("water_tank_cleaning", "Water tank cleaning", "home", "service", "repeating", HALF_YEARLY, warn=(7,), follow=(14,)),
    _p("pest_control", "Pest control", "home", "service", "repeating", QUARTERLY, warn=(7,), follow=(7,)),
    _p("house_cleaning", "House cleaning", "home", "service", "repeating", WEEKLY),
    _p("gas_cylinder", "Gas cylinder refill", "home", "refill", "once", warn=(2,), follow=(1, 3), kw="lpg booking"),
    _p("inverter", "Inverter maintenance", "home", "service", "repeating", QUARTERLY, warn=(3,), follow=(7,), kw="battery ups"),
    _p("solar_cleaning", "Solar panel cleaning", "home", "service", "repeating", "FREQ=MONTHLY;BYMONTHDAY=1", follow=(3,)),
    _p("cctv", "CCTV maintenance", "home", "service", "repeating", HALF_YEARLY, warn=(7,), follow=(14,)),
    _p("appliance_service", "Appliance servicing", "home", "service", "repeating", YEARLY, warn=(14,), follow=(14,), kw="washing machine fridge"),
    _p("water_motor", "Water motor maintenance", "home", "service", "repeating", HALF_YEARLY, warn=(7,), follow=(14,), kw="pump"),
    _p("house_painting", "House painting", "home", "service", "once", warn=(14,)),
    _p("construction_payment", "Construction payment", "home", "pay", "once", warn=(3,), follow=(3, 7), kw="contractor builder"),
    _p("material_delivery", "Material delivery", "home", "deliver", "once", kw="cement sand"),
    _p("contractor_followup", "Contractor follow-up", "home", "follow_up", "once", follow=(3, 7)),
    _p("warranty_claim", "Warranty claim", "home", "submit", "expiry", warn=(14, 3, 0)),

    # ---------------- Vehicle and transport
    _p("car_service", "Car servicing", "vehicle", "service", "repeating", HALF_YEARLY, warn=(7,), follow=(14,)),
    _p("bike_service", "Bike servicing", "vehicle", "service", "repeating", QUARTERLY, warn=(7,), follow=(14,)),
    _p("engine_oil", "Engine oil change", "vehicle", "service", "once", warn=(7,), follow=(7,)),
    _p("tyre_replacement", "Tyre replacement", "vehicle", "service", "once", warn=(7,)),
    _p("battery_replacement", "Battery replacement", "vehicle", "service", "once", warn=(7,)),
    _p("vehicle_maintenance", "General vehicle maintenance", "vehicle", "service", "repeating", QUARTERLY, warn=(3,), follow=(7,)),
    _p("fastag_recharge", "FASTag recharge", "vehicle", "pay", "repeating", MONTHLY, warn=(1,), kw="toll"),
    _p("road_tax", "Road tax", "vehicle", "pay", "expiry", warn=(30, 7, 0), follow=(7,)),

    # ---------------- Education and students
    _p("study", "Study session", "education", "do", "repeating", DAILY, at="18:00"),
    _p("assignment", "Assignment submission", "education", "submit", "expiry", warn=(3, 1, 0), follow=(1,)),
    _p("exam", "Exam", "education", "attend", "once", warn=(7, 1), lead=120),
    _p("exam_prep", "Exam preparation", "education", "do", "repeating", DAILY, at="19:00"),
    _p("college_fees", "College fees", "education", "pay", "expiry", warn=(14, 3, 0), follow=(3, 7)),
    _p("scholarship", "Scholarship application", "education", "submit", "expiry", warn=(14, 3, 0)),
    _p("placement_registration", "Placement registration", "education", "submit", "expiry", warn=(3, 1, 0)),
    _p("coding_practice", "Coding practice", "education", "do", "repeating", DAILY, at="20:00", kw="leetcode dsa"),
    _p("revision", "Revision", "education", "do", "repeating", WEEKLY),
    _p("course_completion", "Course completion", "education", "submit", "expiry", warn=(14, 3, 0), follow=(3,)),
    _p("project_submission", "Project submission", "education", "submit", "expiry", warn=(7, 1, 0), follow=(1,)),
    _p("certification_exam", "Certification exam", "education", "attend", "once", warn=(7, 1), lead=120),
    _p("library_return", "Library book return", "education", "submit", "expiry", warn=(2, 0), follow=(1, 3)),
    _p("internship_application", "Internship application", "education", "submit", "expiry", warn=(7, 1, 0)),
    _p("admission_deadline", "Admission deadline", "education", "submit", "expiry", warn=(14, 3, 0)),

    # ---------------- Career and professional
    _p("office_meeting", "Office meeting", "career", "attend", "once", lead=15),
    _p("job_interview", "Job interview", "career", "attend", "once", warn=(1,), lead=120),
    _p("job_application", "Job application deadline", "career", "submit", "expiry", warn=(3, 0)),
    _p("recruiter_followup", "Recruiter follow-up", "career", "follow_up", "once", follow=(3, 7)),
    _p("daily_report", "Daily work report", "career", "submit", "repeating", "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR", at="18:00"),
    _p("timesheet", "Timesheet submission", "career", "submit", "repeating", "FREQ=WEEKLY;BYDAY=FR", at="16:00", follow=(3,)),
    _p("salary_followup", "Salary follow-up", "career", "follow_up", "once", follow=(3, 7)),
    _p("performance_review", "Performance review", "career", "attend", "once", warn=(3,), lead=30),
    _p("project_deadline", "Project deadline", "career", "submit", "expiry", warn=(7, 1, 0), follow=(1,)),
    _p("client_meeting", "Client meeting", "career", "attend", "once", warn=(1,), lead=30),
    _p("email_followup", "Email follow-up", "career", "follow_up", "once", follow=(2, 5)),
    _p("resume_update", "Update resume", "career", "do", "repeating", QUARTERLY),
    _p("social_posting", "Social media post", "career", "do", "repeating", "FREQ=WEEKLY;BYDAY=TU,TH"),
    _p("skill_development", "Skill development", "career", "do", "repeating", WEEKLY),
    _p("contract_renewal", "Employment contract renewal", "career", "renew", "expiry", warn=(60, 30, 0), follow=(7,)),

    # ---------------- Travel and events
    _p("flight", "Flight departure", "travel", "depart", "once", warn=(1,), lead=180, kw="plane airport"),
    _p("train", "Train departure", "travel", "depart", "once", warn=(1,), lead=120, kw="railway irctc"),
    _p("hotel_checkin", "Hotel check-in", "travel", "attend", "once", warn=(1,), lead=120),
    _p("hotel_checkout", "Hotel checkout", "travel", "attend", "once", lead=60),
    _p("web_checkin", "Web check-in", "travel", "submit", "once", lead=60, kw="boarding pass"),
    _p("trip_packing", "Pack for the trip", "travel", "do", "once"),
    _p("visa_application", "Visa application", "travel", "submit", "expiry", warn=(30, 7, 0), follow=(3,)),
    _p("ticket_booking", "Book tickets", "travel", "submit", "expiry", warn=(7, 1, 0)),
    _p("travel_cancellation", "Booking cancellation deadline", "travel", "cancel", "expiry", warn=(2, 0)),
    _p("event_registration", "Event registration", "travel", "submit", "expiry", warn=(7, 1, 0)),
    _p("wedding_attendance", "Wedding to attend", "family", "attend", "once", warn=(7, 1), lead=120),
    _p("travel_insurance", "Buy travel insurance", "travel", "submit", "expiry", warn=(7, 1, 0)),

    # ---------------- Shopping and deliveries
    _p("expected_delivery", "Expected delivery", "shopping", "deliver", "once", kw="order parcel courier"),
    _p("return_deadline", "Product return deadline", "shopping", "submit", "expiry", warn=(2, 0)),
    _p("refund_followup", "Refund follow-up", "shopping", "follow_up", "once", follow=(3, 7, 14)),
    _p("grocery_refill", "Grocery stock refill", "shopping", "refill", "repeating", WEEKLY),
    _p("coupon_expiry", "Coupon expiry", "shopping", "expire", "expiry", warn=(3, 0)),
    _p("product_exchange", "Product exchange", "shopping", "submit", "expiry", warn=(2, 0)),
    _p("warranty_registration", "Register warranty", "shopping", "submit", "expiry", warn=(3, 0)),
    _p("pending_purchase", "Pending purchase", "shopping", "do", "once", follow=(3,)),
    _p("order_pickup", "Order pickup", "shopping", "do", "once", follow=(1,)),
    _p("support_followup", "Customer support follow-up", "shopping", "follow_up", "once", follow=(2, 5)),

    # ---------------- Small business and freelancers
    _p("supplier_invoice", "Pay a supplier invoice", "business", "pay", "expiry", warn=(7, 1, 0), follow=(3, 7)),
    _p("vendor_payment", "Vendor payment", "business", "pay", "repeating", MONTHLY, warn=(3,), follow=(3, 7)),
    _p("gst_filing", "GST filing", "business", "submit", "repeating", "FREQ=MONTHLY;BYMONTHDAY=20", warn=(5, 1), follow=(1, 3), kw="gstr tax"),
    _p("employee_salaries", "Employee salaries", "business", "pay", "repeating", "FREQ=MONTHLY;BYMONTHDAY=1", warn=(3,), follow=(1,), kw="payroll"),
    _p("customer_followup", "Customer follow-up", "business", "follow_up", "once", follow=(3, 7)),
    _p("lead_followup", "Lead follow-up", "business", "follow_up", "once", follow=(2, 5, 10), kw="sales prospect"),
    _p("business_contract", "Contract renewal", "business", "renew", "expiry", warn=(60, 30, 0), follow=(7,)),
    _p("stock_replenishment", "Stock replenishment", "business", "refill", "repeating", WEEKLY, kw="inventory"),
    _p("order_dispatch", "Order dispatch", "business", "submit", "once", follow=(1,)),
    _p("business_licence", "Business licence renewal", "business", "renew", "expiry", warn=(60, 30, 0), follow=(7,)),
    _p("business_appointment", "Business appointment", "business", "attend", "once", warn=(1,), lead=30),
    _p("client_deliverable", "Client deliverable", "business", "submit", "expiry", warn=(3, 1, 0), follow=(1,)),
    _p("equipment_maintenance", "Equipment maintenance", "business", "service", "repeating", QUARTERLY, warn=(7,), follow=(7,)),
    _p("expense_review", "Business expense review", "business", "do", "repeating", "FREQ=MONTHLY;BYMONTHDAY=1"),
)

# ---------------------------------------------------------------- reasons
#
# The problem: a passport warning that arrives nine months early looks like a
# mistake unless it says why it came so soon. So renewal and expiry reminders
# always carry a reason, and the WhatsApp templates for them have a blank for
# it.
#
# Where the reason comes from, first match wins:
#     1. what the user typed
#     2. the preset's default, below
#     3. the intent's default (INTENT_REASONS)
#
# Rules for every default here, checked by test_whatsapp_resolver.py:
#   - a purpose the person would agree with, never a threat
#   - no legal claims ("illegal", "required by law")
#   - no money consequences ("fee", "fine", "penalty", "interest")
#   - no processing times ("takes weeks"): we do not know them
#
# Each entry is (English, Tamil). Written to read after "Reason for this
# reminder:", so they start "To..." rather than being full sentences.
_PLAN = ("To plan the renewal before it expires", "காலாவதியாகும் முன் புதுப்பிக்கத் திட்டமிடுவதற்காக")
_RENEW = ("To renew it before it expires", "காலாவதியாகும் முன் புதுப்பிப்பதற்காக")
_POLICY = ("To renew before the policy end date", "பாலிசி காலம் முடியும் முன் புதுப்பிப்பதற்காக")
_DECIDE = ("To decide whether to renew before it ends", "முடிவதற்கு முன் புதுப்பிப்பதா என முடிவு செய்வதற்காக")
_LAPSE = ("To renew before it lapses", "காலாவதியாகும் முன் புதுப்பிப்பதற்காக")
_CONTRACT = ("To review the contract before it ends", "ஒப்பந்தம் முடிவதற்கு முன் அதைச் சரிபார்ப்பதற்காக")

PRESET_REASONS: dict[str, tuple[str, str]] = {
    "medicine_expiry": ("To replace it before it expires", "காலாவதியாகும் முன் மாற்றுவதற்காக"),
    "health_insurance": ("To renew before the cover end date", "காப்பீட்டுக் காலம் முடியும் முன் புதுப்பிப்பதற்காக"),
    "passport": _PLAN,
    "visa": _PLAN,
    "work_permit": _PLAN,
    "driving_licence": _RENEW,
    "pollution_certificate": _RENEW,
    "fitness_certificate": _RENEW,
    "certification": _RENEW,
    "digital_signature": _RENEW,
    "trade_licence": _RENEW,
    "business_licence": _RENEW,
    "vehicle_insurance": _POLICY,
    "life_insurance": _POLICY,
    "rental_agreement": ("To review and renew the agreement before it ends",
                         "ஒப்பந்தம் முடிவதற்கு முன் சரிபார்த்துப் புதுப்பிப்பதற்காக"),
    "membership": _DECIDE,
    "gym_membership": _DECIDE,
    "amc": _DECIDE,
    "domain_renewal": _LAPSE,
    "hosting_renewal": _LAPSE,
    "contract_renewal": _CONTRACT,
    "business_contract": _CONTRACT,
    "warranty_expiry": ("To report any fault before the warranty ends",
                        "உத்தரவாதக் காலம் முடிவதற்கு முன் ஏதேனும் குறைபாட்டைத் தெரிவிப்பதற்காக"),
    "coupon_expiry": ("So you know when it expires", "அது காலாவதியாகும் தேதியை நீங்கள் அறிவதற்காக"),
    # Not renewal or expiry: shown in email and calls only.
    "fd_maturity": ("To decide whether to renew or withdraw",
                    "புதுப்பிப்பதா அல்லது திரும்பப் பெறுவதா என முடிவு செய்வதற்காக"),
    "income_tax_filing": ("To file before the due date", "கடைசி தேதிக்கு முன் தாக்கல் செய்வதற்காக"),
    "warranty_claim": ("To claim before the warranty ends", "உத்தரவாதக் காலம் முடிவதற்கு முன் கோருவதற்காக"),
    "return_deadline": ("To return it before the return window closes",
                        "திருப்பி அனுப்பும் காலம் முடிவதற்கு முன் திருப்பி அனுப்புவதற்காக"),
}

# The last resort for the two intents whose WhatsApp templates carry a reason.
INTENT_REASONS: dict[str, tuple[str, str]] = {
    "renew": ("To plan the renewal before the due date", "கடைசி தேதிக்கு முன் புதுப்பிக்கத் திட்டமிடுவதற்காக"),
    "expire": ("So you know before it expires", "காலாவதியாகும் முன் நீங்கள் அறிந்துகொள்வதற்காக"),
}

PRESETS = tuple(
    replace(p, reason=PRESET_REASONS[p.id][0], reason_ta=PRESET_REASONS[p.id][1])
    if p.id in PRESET_REASONS
    else p
    for p in PRESETS
)
PRESETS_BY_ID = {p.id: p for p in PRESETS}

# A reason longer than this is shortened on WhatsApp (email keeps it whole).
# Meta states no limit for a blank's value; this keeps the message short.
MAX_TEMPLATE_REASON = 150


@dataclass(frozen=True)
class ResolvedReason:
    text: str | None
    source: str | None  # "user" | "preset" | "intent" | None
    notes: tuple[str, ...] = ()


def _clean_reason(value: str | None) -> str:
    """Single spaces, no trailing full stop (the template adds its own)."""
    text = re.sub(r"\s+", " ", value or "").strip()
    return text.rstrip(" .!?;:,").strip()


def resolve_reason(reminder, language: str = "english", *, for_whatsapp: bool = False) -> ResolvedReason:
    """
    The reason a reminder gives, in the person's language.

    User's own words first, then the preset's default, then the intent's.
    Never returns an empty or whitespace-only text: those count as missing.

    for_whatsapp: a user's reason with words Meta reads as marketing
    ("discount", "offer"...) is not put in a utility template. The default is
    used there instead and the note says why; email and calls keep the
    user's words.
    """
    tamil = language in ("tamil", "ta")
    notes: list[str] = []

    user = _clean_reason(getattr(reminder, "reason", None))
    if user:
        flagged = _marketing_word(user) if for_whatsapp else None
        if flagged is None:
            if for_whatsapp and len(user) > MAX_TEMPLATE_REASON:
                user = user[: MAX_TEMPLATE_REASON - 1].rstrip() + "…"
                notes.append(f"Your reason was shortened to {MAX_TEMPLATE_REASON} characters for WhatsApp.")
            return ResolvedReason(user, "user", tuple(notes))
        notes.append(
            f"Your reason contains '{flagged}', which Meta may treat as marketing, so "
            "WhatsApp uses the default reason. Email and calls keep your words."
        )

    preset = PRESETS_BY_ID.get(getattr(reminder, "preset_id", None) or "")
    if preset is not None and preset.id in PRESET_REASONS:
        text = PRESET_REASONS[preset.id][1 if tamil else 0]
        return ResolvedReason(text, "preset", tuple(notes))

    from app.services.reminder_intents import effective_intent

    default = INTENT_REASONS.get(effective_intent(reminder))
    if default:
        return ResolvedReason(default[1 if tamil else 0], "intent", tuple(notes))
    return ResolvedReason(None, None, tuple(notes))


def _marketing_word(text: str) -> str | None:
    from app.services.whatsapp_templates import BANNED_WORDS

    lower = f" {text.casefold()} "
    return next((w.strip() for w in BANNED_WORDS if w in lower), None)
