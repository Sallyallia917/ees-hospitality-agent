from services.booking_service import BookingService
from services.refund_case_service import RefundCaseService
from services.refund_workflow import RefundWorkflow
from services.task_service import TaskService
from services.ticket_service import TicketService
from services.conversation_orchestrator import ConversationOrchestrator


def build_refund_enabled_orchestrator(db_path, booking_service=None):
    tickets = TicketService(db_path)
    tasks = TaskService(db_path)
    cases = RefundCaseService(db_path)
    workflow = RefundWorkflow(tickets, tasks, cases)
    agent = ConversationOrchestrator(
        booking_service=booking_service or BookingService(),
        ticket_service=tickets,
        refund_workflow=workflow,
    )
    return agent, tickets, tasks, cases
