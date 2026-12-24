"""Every kind of alert: what it is called, who may see it and which page it opens."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Kind:
    label: str
    scope: str = ""  # the permission a role needs. Empty: everyone who works there
    link: str = ""
    hint: str = ""


STAFF = {
    "new_order": Kind("New online orders", "orders", "/dashboard/online", "A customer ordered in your app"),
    "order_cancelled": Kind("Cancelled online orders", "orders", "/dashboard/orders", "A customer cancelled an order"),
    "bill_requested": Kind("Bill requests", "tables", "/dashboard/tables", "A table asked for the bill"),
    "customer_message": Kind(
        "Messages from customers", "customers", "/dashboard/customers?segment=enquiries", "Written on your Contact page"
    ),
    "print_failed": Kind("Printing problems", "orders", "/dashboard/printers", "A ticket or bill did not print"),
    "stock_low": Kind("Low stock", "inventory", "/dashboard/inventory/items", "An item reached its minimum"),
    "stock_short": Kind("Stock below zero", "inventory", "/dashboard/inventory/items", "More was sold than was on record"),
    "stock_problem": Kind("Stock not updated", "inventory", "/dashboard/recipes", "A recipe stopped a stock update"),
    "expiry": Kind("Food about to expire", "inventory", "/dashboard/inventory/items", "Use it or record the waste"),
    "waste_waiting": Kind(
        "Waste to approve", "inventory", "/dashboard/inventory/wastage", "Stock changes when you approve it"
    ),
    "wastage": Kind("High wastage", "inventory", "/dashboard/inventory/wastage", "A weekly check on Mondays"),
    "food_cost": Kind("Food cost", "recipe_costs", "/dashboard/reports?tab=food-cost", "A dish went over its target"),
    "payables": Kind("Bills to pay", "expenses", "/dashboard/expenses/bills", "Coming up, due and overdue"),
    "supplier_due": Kind("Suppliers to pay", "procurement", "/dashboard/procurement", "Purchases due and overdue"),
    "customer_credit": Kind("Customers to pay you", "customers", "/dashboard/customers", "Statements due and overdue"),
    "subscription_ending": Kind("Meal plans ending", "customers", "/dashboard/meal-plans", "Ask the customer to renew"),
    "payroll_due": Kind("Salaries", "payroll", "/dashboard/payroll", "Last month is not approved or paid yet"),
    "whatsapp": Kind("WhatsApp", "whatsapp", "/dashboard/whatsapp", "Your number stopped working or Meta sent a warning"),
    "books_problem": Kind("Accounts", "accounting", "/dashboard/accounting", "The books need a check"),
    "tasks_missed": Kind("Missed routine tasks", "todos", "/dashboard/todos", "A daily check for the day before"),
    "info": Kind("Other news"),
}

CUSTOMER = {
    "order_update": Kind("Your orders", link="/orders", hint="When the kitchen starts, and when your food is ready"),
    "plan_ending": Kind("Your meal plan", link="/notifications", hint="When your plan is about to end"),
}


def staff_kinds(membership) -> list[str]:
    """The kinds this person's role covers. None means a platform admin, who sees all."""
    if membership is None or membership.role.code == "owner":
        return list(STAFF)
    scopes = set(membership.role.permissions.filter(action="View").values_list("scope", flat=True))
    return [code for code, kind in STAFF.items() if not kind.scope or kind.scope in scopes]
