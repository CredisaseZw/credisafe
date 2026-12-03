import re
import random
import string
from datetime import datetime, timedelta
from django.utils import timezone
from payments.services import PaymentService
from users.models import Person
from credit.models import CreditCheck, CreditHistory, LendingContract, CreditCheckAudit, Receipt
from chatbot.whatsapp_client import WhatsAppClient
import logging
from chatbot.models import WhatsAppMessage
from chatbot.validators import validate_name, validate_address
import time
from decimal import Decimal
from django.db.models import Sum
from django.conf import settings

logger = logging.getLogger(__name__)

class MessageHandler:
    def __init__(self):
        self.whatsapp = WhatsAppClient()
    
    def generate_otp(self):
        """Generate 6-digit OTP"""
        return ''.join(random.choices(string.digits, k=4))
    
    def send_sms(self, phone_number, message):
        """Send SMS using your SMS provider (e.g., Africa's Talking)"""
        from django.conf import settings
        from requests import request
        sms_api = settings.SMS_API_KEY
        sms_url = settings.SMS_URL
        params = (
            {
                "apikey": sms_api,
                "mobiles": phone_number,
                "sms": message,
            }
            
        )
        response = request.get(sms_url, params=params)
        # Implement your SMS sending logic here
        # This is a placeholder
        logger.info(f"SMS to {phone_number}: {message}")
        return True
    
    def handle_incoming_message(self, from_number, message_text,message_id=None,media_url=None, is_quoted=False, direction="incoming"):
        """Main handler for incoming WhatsApp messages"""
        # Save incoming message
        if message_id:
            existing = WhatsAppMessage.objects.filter(
                whatsapp_message_id=message_id,
                direction='incoming'
            ).first()
            if existing:
                logger.info(f"Duplicate message {message_id} from {from_number} - ignoring")
                return
        
        # Get or create person
        person, created = Person.objects.get_or_create(
            phone_number=from_number,
            is_active=True,
            defaults={'user_mode': 'signup', 'user_status': 'national_id'}
        )
        if message_text.lower() in ["help", "support", "how it works"]:
            from .helpers import handle_how_it_works
            message = handle_how_it_works()
            title_one ="Terms and Conditions" if message_text.lower() =='help' else "Continue"
            buttons =[
                {"id":"1","title":title_one},
                {"id":"2","title":"Exit"}
            ]
            return self.whatsapp.send_interactive_buttons(from_number, message)
        
        if message_text.lower() in ["terms and conditions", 'privacy policy','agree and continue']:
            if message_text.lower() == 'agree and continue':
                # person.user_mode = 'signup'
                # person.user_status = 'national_id'
                # person.save(update_fields=['user_mode', 'user_status'])
                self.whatsapp.send_message(
                    from_number,
                    "You have accepted terms and conditions of Credi."
                )
            else:
                from .helpers import welcome
                welcome_message = welcome()
                return self.whatsapp.send_interactive_buttons(
                    from_number,
                    welcome_message,
                    [
                        # {'id': 'accept_terms', 'title': 'Agree and Continue'},
                        # {'id': 'how_it_works', 'title': 'How It Works'},
                        {'id': 'reject_terms', 'title': 'Exit'},
                    ]
                )
        
        if message_text.lower().startswith("verify ") and from_number[-8:] in ["79586059","72219151"]:
            from chatbot.services import verify_person_service
            national_id = message_text[7:].strip()
            person = Person.objects.filter(national_id__iexact=national_id).first()

            if not person:
                self.whatsapp.send_message(
                    from_number,
                    f"No person found with ID {national_id}."
                )
                return

            verify_person_service(person)

            self.whatsapp.send_message(
                from_number,
                f"Verification process started for {person.full_name}."
            )
            return
        
        if person and not person.is_active:
            self.whatsapp.send_message(
                from_number,
                "Your account is currently inactive. Please contact support, 263715239711 for assistance."
            )
            return
        
        # Store message first - this ensures it's saved even if processing fails
        # But only for actual incoming messages (not system/status)
        if message_text or message_id:
            incoming_msg = WhatsAppMessage.objects.create(
                person=person,
                direction=direction,  # Strictly incoming
                content=message_text or f"Interactive response: {message_id}",
                whatsapp_message_id=message_id,  # Always save the message_id
                user_current_mode = person.user_status
                # message_type=message_type,
                # raw_payload=message_data
            )
            logger.info(f"Saved incoming message {message_id} from {from_number}")

        if person.is_verified and person.user_mode !='borrower_signup' and  message_text.lower() in ["hi", "hello", "hey","hie"]:
            return self.welcome_user(person)
        
        if message_text.lower() in ["exit", "quit", "q","cancel","home"]:
            return self.show_main_menu(person)
        
        if (message_text
            and message_text.strip().lower() == "back"
            ):
            previous_status = self.handle_back_navigation(person, from_number)

            if previous_status:
                return self.handle_incoming_message(
                    from_number=from_number,
                    message_text="",
                    message_id=None,
                    media_url=None,
                    is_quoted=False,
                    direction="incoming",
                )

        
        if person.user_mode == 'login':
            return self.handle_login(person, message_text)
        elif person.user_mode =="inquiry_payment":
            return self.handle_report_payment_method(person, message_text)
        elif person.user_mode =="payment_mode":
            return self.handle_route_payments(person, message_text)
        elif person.user_mode =="borrower_confirmation":
            return self.handle_borrower_confirmation(person, message_text)
        elif person.user_mode =="accept_status_check":
            return self.handle_accept_status_check(person, message_text)
        elif person.user_mode=="lender_activation_payment":
            return self.handle_lender_activation_payment(person, message_text)
        elif person.user_mode =="addition_aborted":
            return self.whatsapp.send_message(person.phone_number, "You rejected addition of your details to Credi. Please contact us at +263715239711 if you change your mind or if you have any questions.")
        
        elif person.user_mode == "edit_borrower":
            return self.whatsapp.send_message(person.phone_number, "This feature is currently in staging, stay tuned for updates!")
        elif person.user_mode =='borrower_signup':
            return self.handle_new_borrower(person, message_text)
        
        elif person.user_mode in ["edit_profile", "signup"]:
            return self.handle_signup(person, message_text,media_url)
        elif person.user_mode == 'credit_check' or message_text.lower() =="give credit":
            
            return self.handle_credit_check(person, message_text)
        elif person.user_mode == 'offer_service' or message_text.lower() in ["check credit status", "check"]:
            # return self.whatsapp.send_message(person.phone_number, "This feature is currently in staging, stay tuned for updates!")
            return self.handle_offer_service(person, message_text)
        elif person.user_mode == 'lend_money':
            # return self.whatsapp.send_message(person.phone_number, "Lending Option in dev..")
            return self.handle_lend_money(person, message_text)
        elif person.user_mode =="accept_credit":
            return self.handle_accept_credit(person, message_text)
        
        elif person.user_mode == "accounting" or message_text.lower() in ["accounting", "receipt"]:
            return self.handle_accounting(person, message_text)
        elif person.user_mode == 'receipting':
            return self.handle_receipting(person, message_text)
        elif person.user_mode == 'statements' or message_text.lower() in ["statements", "statement"]:
            return self.handle_statements(person, message_text)
        
        elif person.user_mode == 'track_lended':
            # return self.whatsapp.send_message(person.phone_number, "Tracking Logic in dev..")
            
            return self.handle_track_lended(person, message_text)
        elif person.user_mode == 'settle_debt':
            return self.whatsapp.send_message(person.phone_number, "This feature is in development")
            
            return self.handle_settle_debt(person, message_text)
        elif person.user_mode == 'welcome':
            return self.welcome_user(person)
        else:
            return self.show_main_menu(person)
        
    def handle_back_navigation(self, person, from_number):
        current_status = person.user_status

        previous_message = WhatsAppMessage.objects.filter(
            person=person,
            direction='incoming',
            user_current_mode__isnull=False
        ).exclude(
            user_current_mode=current_status
        ).order_by('-timestamp').first()

        if not previous_message:
            self.whatsapp.send_message(
                from_number,
                "You are already at the first step. There is no previous step to return to."
            )
            return None

        previous_status = previous_message.user_current_mode

        person.user_status = previous_status
        person.save(update_fields=['user_status'])

        return previous_status
    
    def handle_route_payments(self, person, message_text):
        """
        Handle the user's response to the payment method selection.
        This is called when user_mode is 'payment_mode'.
        """
        if person.user_status =="inquiry_payment":
            return self.handle_report_payment_method(person, message_text)
        elif person.user_status =='record_upload_payment':
            ...
    
    def handle_accept_status_check(self, person, message_text):
        #Person object here is the person being checked
        pending_credit_check = person.get_session_key("pending_credit_check_id")
        credit_check = CreditCheck.objects.filter(id=pending_credit_check).first()
        if not credit_check:
            self.whatsapp.send_interactive_buttons(person.phone_number, "No pending credit check found. Please contact support if you believe this is an error.")
            person.user_mode = "welcome"
            person.save(update_fields=["user_mode"])
            return self.show_main_menu(person)
        checker = credit_check.checker
        
        if credit_check.is_expired():
            credit_check.status = "expired"
            credit_check.save(update_fields=["status"])
            self.whatsapp.send_interactive_buttons(person.phone_number, f"The credit check request has expired, wait for {checker.full_name} to initiate a new request.")
            buttons = [
                {'id':'check', 'title': 'Check Credit Status'},
                {'id':'cancel', 'title': 'Cancel'},
                {'id': 'exit', 'title': 'Exit'},]
            return self.whatsapp.send_interactive_buttons(checker.phone_number, f"The credit check request has expired. Please initiate a new request.",buttons)
        
        if message_text.lower() in ["reject", "no", "cancel", "exit"] and credit_check:
            credit_check.status = "rejected"
            person.user_mode = "welcome"
            person.save(update_fields=["user_mode"])
            credit_check.save(update_fields=["status"])
            message_to_checker = f"{person.full_name} ({person.national_id}) has rejected your credit status check request."
            self.whatsapp.send_message(credit_check.checker.phone_number, message_to_checker)
            return self.whatsapp.send_message(person.phone_number, "You have rejected the credit status check request.")
        
        try:
            otp_code = int(message_text.strip())
        except ValueError:
            buttons = [
                {'id':'cancel', 'title': 'Cancel'},
                {'id': 'exit', 'title': 'Exit'},
            ]
            return self.whatsapp.send_interactive_buttons(person.phone_number, "Invalid PIN. Please type your pincode to use Credi.", buttons)
        if int(person.otp_code) == otp_code:
            message_to_checker = (
                f"{person.full_name} ({person.national_id}) has accepted your "
                f"credit status check request."
            )
            self.whatsapp.send_message(checker.phone_number, message_to_checker)

            credit_check.status = 'verified'
            credit_check.otp_verified_at = timezone.now()
            credit_check.save()

            time.sleep(1)
            self.whatsapp.send_message(
                person.phone_number,
                f"You have accepted the credit status check request from {checker.full_name}."
            )

            CreditCheckAudit.objects.create(
                credit_check=credit_check,
                action='credit_viewed',
                details={'method': 'otp_verified'},
                performed_by_phone=person.phone_number
            )
 
            # ---- NEW: branch on the feature flag -------------------------
            if settings.CREDIT_REPORT_PAYWALL_ENABLED:
                from .validators import has_available_credit_check
                if has_available_credit_check(checker):
                    return self.deliver_credit_report(credit_check, person)
                return self.request_report_payment(credit_check, person)
            
            else:
                return self.deliver_credit_report(credit_check, person)
            # -------------------------------------------------------------

        else:
            return self.whatsapp.send_interactive_buttons(
                person.phone_number,
                "Invalid PIN, please type your correct pincode before the request expires."
            )
    
    def deliver_credit_report(self, credit_check, person):
        """
        Generate the credit report and send it to the checker.
        Called either directly (paywall off) or after successful $1 payment.
        Idempotent-ish: if the report was already delivered, do nothing.
        """
        if credit_check.status == 'completed' and credit_check.checked_at:
            return True   # already delivered

        checker = credit_check.checker

        credit_history = self.get_credit_history(person)
        credit_check.credit_history_snapshot = credit_history
        credit_check.status     = 'completed'
        credit_check.checked_at = timezone.now()
        credit_check.save()

        response = self.format_credit_report(person, credit_history)
        self.whatsapp.send_message(checker.phone_number, response)
        time.sleep(3)

        response = (
            f"Would you like to give credit to {person.full_name} - "
            f"{person.national_id}?\n\n"
        )
        buttons = [
            {'id': 'lend_money', 'title': 'Yes'},
            {'id': 'no', 'title': 'No'},
        ]
        self.whatsapp.send_interactive_buttons(checker.phone_number, response, buttons)

        checker.user_mode = 'lend_money'
        checker.save(update_fields=["user_mode"])
        return True
    
    def handle_report_payment_method(self, person, message_text):
        """
        Checker replied to 'choose a payment method'.
        message_text is the button id, e.g. 'pay_ECOCASH' or 'pay_cancel'.
        """
        last_payment_method= person.get_session_key("payment_method",'ecocash')
        credit_check_id = person.get_session_key('pending_report_credit_check_id')
        credit_check = CreditCheck.objects.filter(id=credit_check_id).first()
        if not credit_check:
            person.user_mode = 'welcome'
            person.save(update_fields=['user_mode'])
            return self.whatsapp.send_message(
                person.phone_number,
                "No pending report request found. Please start again."
            )

        text = message_text.strip().lower()
        if text in ('pay_cancel', 'cancel', 'no', 'exit'):
            credit_check.status = 'cancelled'
            credit_check.save(update_fields=['status'])
            person.user_mode = 'welcome'
            person.save(update_fields=['user_mode'])
            return self.whatsapp.send_message(
                person.phone_number,
                "You cancelled the report payment. The credit report will not be generated"
            )
            
        payment_methods = ['ecocash', 'innbucks', 'omari']
        method = text
        if person.user_status =="payment_method":
            if not method in payment_methods:
                from .helpers import get_whatsapp_payments_options
                return get_whatsapp_payments_options(person, "Please choose a valid payment method.")
                
                
        if text in payment_methods:
            person.user_status ="payment_number"
            person.save(update_fields=['user_status'])
            person.set_session_data('payment_method', text)
            return self.whatsapp.send_message(
                person.phone_number,
                f"You selected {text}. Please enter your *{text}* phone number to proceed with the payment. eg 077XXXXXX"
            )
        if person.user_status =="payment_number":
            person.user_status ="inquiry_payment"
            if not len(text) == 10:
                return self.whatsapp.send_interactive_buttons(
                    person.phone_number,
                    "Invalid phone number. Please enter a valid phone number to proceed with the payment. e.g 077XXXXXXX"
                )
            last_payment_method = person.get_session_key("payment_method")
            person.set_session_data(f'{last_payment_method}_number', text)
            person.save(update_fields=['user_status'])

        # --- Charge the checker ---
        payment_phone_number = person.get_session_key(f'{last_payment_method}_number', person.phone_number)
        try:
            from credit.models import ServiceFee
            fee_ob = ServiceFee.objects.filter(service_type='credit_check').last()
            amount =getattr(fee_ob, 'amount') if fee_ob else settings.CREDIT_REPORT_FEE_AMOUNT
            currency =getattr(fee_ob, 'currency') if fee_ob else settings.CREDIT_REPORT_FEE_CURRENCY
            
            
            payment = PaymentService.charge(
                phone_number=payment_phone_number,
                amount=amount,
                currency=currency,
                description=f"Credit report fee for viewing {credit_check.subject.full_name} credit history",
                payment_method=last_payment_method,
                payer=person,
                metadata={
                    'kind': 'credit_report_fee',
                    'credit_check_id': credit_check.id,
                    'service': 'credit_check',
                },
            )
        except Exception as exc:
            self.whatsapp.send_interactive_buttons(
                person.phone_number,
                f"Could not start the payment: {exc}. Please try again or cancel."
            )
            return False

        # Link the payment to the credit check for completion routing
        credit_check.payment_reference = payment.reference
        credit_check.status = 'payment_processing'
        credit_check.save(update_fields=['status', 'payment_reference'])

        person.user_mode   = 'welcome'   # reset, we're waiting for the webhook/poller
        person.user_status = 'welcome'
        person.save(update_fields=['user_mode', 'user_status'])

        self.whatsapp.send_message(
            person.phone_number,
            f"A payment request of {payment.amount} {payment.currency} to YALA for your Credi Enquiry has been sent to {payment_phone_number}.\n\n"
            f"Once payment is complete, you will receive *3 additional free* credit checks, giving you a total of 4 credit checks within one month.\n\n"
            f"Please check your phone for the {last_payment_method} payment prompt and enter your PIN to approve the transaction.\n\n"
            f"Please note: The 3 additional free credit checks are valid for one month only. Any unused checks will expire at the end of the month."
        )
        return True
    
    def request_report_payment(self, credit_check, person):
        """
        Ask the checker to pick a payment method for the $1 report fee.
        Sets the checker's user_mode so the next message is routed to
        handle_report_payment_method.
        """
        from .helpers import get_whatsapp_payments_options
        from credit.models import ServiceFee
        fee_ob = ServiceFee.objects.filter(service_type='credit_check').last()
        checker = credit_check.checker

        credit_check.status = 'awaiting_payment'
        credit_check.save(update_fields=['status'])

        amount   = getattr(fee_ob, 'amount') if fee_ob else settings.CREDIT_REPORT_FEE_AMOUNT
        currency =  getattr(fee_ob, 'currency') if fee_ob else settings.CREDIT_REPORT_FEE_CURRENCY

        payment_message=(
            f"To view {person.full_name}'s credit status, a fee of "
            f"{currency} {amount}  is required.\n\n Please select a payment method below or reply 'cancel' to cancel the request."
        )
        get_whatsapp_payments_options(checker, payment_message)
        
        checker.user_mode   = 'inquiry_payment'
        checker.user_status = 'payment_method'
        checker.set_session_data('pending_report_credit_check_id', credit_check.id)
        checker.save(update_fields=["user_mode", "user_status"])
        return True

    def handle_receipting(self, person, message_text):
        if person.user_status == "receipt_date":
            # Handle receipt date here
            selected_credit_to_receipt = person.get_session_key("selected_credit_to_receipt")
            credit = LendingContract.objects.filter(id=selected_credit_to_receipt).first()
            if not credit:
                self.whatsapp.send_message(person.phone_number, "An error occurred. Please try again.")
                person.user_status = None
                person.save(update_fields=["user_status"])
                return self.show_main_menu(person)
            if not message_text:
                response = (
                    "❌ Invalid receipt date. Please enter a valid date "
                    "(e.g., 4 July 2026 or 4/7/2026):"
                )
                self.whatsapp.send_message(person.phone_number, response)
                return False

            formats = [
                "%d %B %Y",   # 4 July 2026
                "%d %b %Y",   # 4 Jul 2026
                "%d/%m/%Y",   # 4/7/2026
                "%d-%m-%Y",   # 4-7-2026
                "%Y-%m-%d",   # 2026-07-04
            ]

            due_date = None

            for fmt in formats:
                try:
                    due_date = datetime.strptime(message_text.strip(), fmt).date()

                    break
                except ValueError:
                    continue

            if due_date is None:
                response = (
                    "❌ Invalid receipt date. Please enter a valid date "
                    "(e.g., 4 July 2026 or 4/7/2026):"
                )
                buttons = [
                            {'id': 'exit', 'title': 'Exit'},
                            ]
                self.whatsapp.send_interactive_buttons(person.phone_number, response, buttons)
                        
                # self.whatsapp.send_message(person.phone_number, response)
                return False

            # Make timezone-aware if USE_TZ=True
            receipt_ob =Receipt.objects.create(
                lending_contract=credit,
                receipt_date=due_date,
                confirmed=False
            )
            person.user_status = "enter_receipt_amount"
            person.set_session_data("pending_receipt_id", receipt_ob.id)
            person.save()
            message = f"Please enter received amount from {credit.borrower.full_name} ({credit.borrower.national_id}) "
            self.whatsapp.send_message(person.phone_number, message)
            return True
        
        elif person.user_status == "enter_receipt_amount":
            pending_receipt_id = person.get_session_key("pending_receipt_id")
            receipt = Receipt.objects.filter(id=pending_receipt_id).first()
            if not receipt:
                self.whatsapp.send_message(person.phone_number, "An error occurred. Please try again. \n RCA-101")
                return self.show_main_menu(person)
            try:
                amount = Decimal(message_text.strip())
                if amount <= 0:
                    raise ValueError
            except:
                buttons = [
                            {'id': 'exit', 'title': 'Exit'},
                            ]
                self.whatsapp.send_interactive_buttons(person.phone_number, "Invalid amount. Please enter a valid number or", buttons)
                        
                # self.whatsapp.send_message(person.phone_number, "Invalid amount. Please enter a valid number.")
                return False
            currency = receipt.lending_contract.currency
            receipt.amount = amount
            receipt.currency = currency  # Default to contract currency
            receipt.save(update_fields=["amount", "currency"])
            person.user_status = "receipt_confirmation"
            person.save(update_fields=["user_status"])
            receipt_date= receipt.receipt_date.strftime("%d %B %Y")
            message = f"You have received {currency}{amount} from {receipt.lending_contract.borrower.full_name} ({receipt.lending_contract.borrower.national_id}) on {receipt_date}"
            buttons = [
                {'id': 'confirm', 'title': "Confirm"},
                {'id': 'back', 'title': 'Back'},
                {'id': 'exit', 'title': 'Exit'},
            ]
            return self.whatsapp.send_interactive_buttons(person.phone_number, message, buttons)
        
        elif person.user_status == "receipt_confirmation":
            if message_text.lower() == "confirm":
                receipt_id = person.get_session_key("pending_receipt_id")
                receipt = Receipt.objects.filter(id=receipt_id).first()
                if not receipt:
                    self.whatsapp.send_message(person.phone_number, "An error occurred. Please try again. \n RCA-102")
                    return self.show_main_menu(person)
                receipt.confirmed = True
                receipt.confirmed_at = timezone.now()
                receipt.save(update_fields=["confirmed", "confirmed_at"])
                person.user_mode = "welcome"
                person.save(update_fields=["user_mode"])
                contract = receipt.lending_contract

                total_paid = (
                    contract.receipts
                    .filter(confirmed=True)
                    .aggregate(total=Sum("amount"))["total"]
                    or Decimal("0.00")
                )

                balance_left = contract.amount - total_paid
                if total_paid >= contract.amount:
                    contract.status = "settled"
                    contract.settled_at = timezone.now()
                    contract.save(update_fields=["status", "settled_at"])

                    balance_left = Decimal("0.00")
                
                self.whatsapp.send_message(person.phone_number, "Receipt confirmed successfully.")
                time.sleep(2)
                self.show_main_menu(person)
                borrower_ob = contract.borrower
                borrower_credit_history = self.get_credit_history(borrower_ob)
                borrower_payment_status = borrower_credit_history.get('default_risk', 'Low Risk')
                message_to_borrower = f"Hi {borrower_ob.full_name}. This is confirmation of your payment of {receipt.currency}{receipt.amount} to {contract.lender.full_name} balance left is {receipt.currency}{balance_left}. Your payment status is {borrower_payment_status}."
                self.whatsapp.send_message(borrower_ob.phone_number, message_to_borrower)
                time.sleep(3)
                return self.show_main_menu(borrower_ob)
        
        
        credits_given = LendingContract.objects.filter(
            lender=person,
            status="active"
        ).order_by("created_at")
        
        credits = list(credits_given)
        # If the user has replied with a number



        #Extract national ID from the selected WhatsApp row text
        if person.user_status =='receipt_person':
            from .validators import extract_national_id
            national_id = extract_national_id(message_text)
            if national_id:
                selected_credit = next(
                    (
                        credit for credit in credits
                        if credit.borrower.national_id == national_id
                    ),
                    None
                )

                if selected_credit:
                    borrower = selected_credit.borrower

                    self.whatsapp.send_message(
                        person.phone_number,
                        f"Please enter receipt date from {borrower.full_name} ({borrower.national_id}) "
                        f"\ne.g. 30/7/2026 for `30th July 2026`"
                    )

                    person.user_status = "receipt_date"
                    person.set_session_data(
                        "selected_credit_to_receipt",
                        selected_credit.id
                    )
                    person.save()
                    return

            else:
            # No matching ID or credit found
                self.whatsapp.send_message(
                    person.phone_number,
                    "Invalid selection. Please select a person from the list and try again or manually enter their national ID."
                )
                return

        if not credits:
            self.whatsapp.send_message(
                person.phone_number,
                "You have no active credits to receipt."
            )
            person.user_mode = "welcome"
            person.save(update_fields=["user_mode"])
            return self.show_main_menu(person)

        
        buttons = []

        for i, credit in enumerate(credits, start=1):
            full_name = credit.borrower.full_name.strip().split()

            first_name = full_name[0]
            last_initial = f"{full_name[-1][0]}." if len(full_name) > 1 else ""

            name = f"{first_name} {last_initial}".strip()
            national_id = str(credit.borrower.national_id).strip()
            balance = f"{credit.currency}{credit.amount}"

            buttons.append({
                'id': str(i),
                'title': name,
                'description': f"{national_id} {balance}"
            })

        buttons.extend([
            {'id': 'back', 'title': 'Back'},
            {'id': 'exit', 'title': 'Exit'}
        ])
        person.user_status = "receipt_person"
        person.save(update_fields=["user_status"])
        sections = [{
            'title': 'Select Payer',
            'rows': buttons
        }]

        return self.whatsapp.send_interactive_list(
            person.phone_number,
            "Tap *Select Person* below to choose the person you want to give a receipt to.",
            sections,
            "Select Person",
        )
    
    def handle_statements(self, person, message_text):
        """
        Generate and send a WhatsApp statement for a person.

        Shows:
        - Contracts where the person is the borrower
        - Contracts where the person is the lender
        - Amounts borrowed/lent
        - Confirmed repayments
        - Outstanding balances
        """
        from decimal import Decimal
        from django.db.models import Sum, Q
        from django.utils import timezone
        from urllib.parse import quote
        

        contracts = (
            LendingContract.objects
            .filter(
                Q(lender=person) | Q(borrower=person)
            )
            .select_related("lender", "borrower")
            .prefetch_related("receipts")
            .order_by("-created_at")
        )

        if not contracts.exists() and not person.oldest_creditor:
            message = (
                "📄 *YOUR CREDIT STATEMENT*\n\n"
                f"Hello {person.full_name} 👋\n\n"
                "You currently have no lending or borrowing records on the system."
            )

            return self.whatsapp.send_interactive_buttons(
                person.phone_number,
                message
            )

        # Totals
        total_borrowed = Decimal("0")
        total_lent = Decimal("0")
        total_repaid = Decimal("0")
        total_outstanding = Decimal("0")

        borrowed_count = 0
        lent_count = 0

        statement_lines = []

        for contract in contracts:
            receipts = contract.receipts.filter(confirmed=True)

            repaid = receipts.aggregate(
                total=Sum("amount")
            )["total"] or Decimal("0")

            outstanding = max(
                contract.amount - repaid,
                Decimal("0")
            )

            is_borrower = contract.borrower_id == person.id
            is_lender = contract.lender_id == person.id

            if is_borrower:
                total_borrowed += contract.amount
                borrowed_count += 1
                total_repaid += repaid
                total_outstanding += outstanding

                role = "📥 Borrowed"
                other_person = contract.lender.full_name

            elif is_lender:
                total_lent += contract.amount
                lent_count += 1
                total_repaid += repaid
                total_outstanding += outstanding

                role = "📤 Lent"
                other_person = contract.borrower.full_name

            else:
                continue

            currency = contract.get_currency_display()

            status_map = {
                "active": "🟢 Active",
                "settled": "✅ Settled",
                "defaulted": "🔴 Defaulted",
                "disputed": "⚠️ Disputed",
                "cancelled": "❌ Cancelled",
                "rejected": "🚫 Rejected",
                "inactive": "⚪ Inactive",
            }

            status = status_map.get(
                contract.status,
                contract.status.title()
            )

            agreement = contract.agreement_number or "N/A"
            start_date = contract.start_date
            human_readable_contract_date = start_date.strftime("%d %B %Y") if start_date else "Not set"
            statement_lines.append(
                f"━━━━━━━━━━━━━━━━━━\n"
                f"*{role}*\n"
                f"{human_readable_contract_date} {other_person} {currency}{outstanding}\n"
            )

        #Header
        message = (
            f"📄 *YOUR CREDIT STATEMENT*\n"
            f"━━━━━━━━━━━━━━━━━━\n\n"
            f"Hello {person.full_name} 👋\n"
            f"Here is your current statement.\n\n"
        )
        
        #     message +=("📊 *SUMMARY*\n"
        #     f"📥 Total borrowed: {total_borrowed:,.2f}\n"
        #     f"📤 Total lent: {total_lent:,.2f}\n"
        #     f"💵 Total repayments: {total_repaid:,.2f}\n"
        #     f"💳 Total outstanding: {total_outstanding:,.2f}\n\n"
        # )
        if person.oldest_creditor:
            statement_lines.append(
                f"━━━━━━━━━━━━━━━━━━\n"
                f"*Creditor Info*\n"
                f"Creditor: {person.oldest_creditor}\n"
                f"💰 Amount: {person.currency} {float(person.amount_owed):.2f}\n"
            )

        # message += (
        #     f"📥 Borrowing agreements: {borrowed_count}\n"
        #     f"📤 Lending agreements: {lent_count}\n\n"
        # )

        # Individual contracts
        message += "📋 *AGREEMENT DETAILS*\n"
        message += "\n\n".join(statement_lines)
        whatsapp_message = (
                f"Hi, I'm {person.full_name or 'N/A'}, "
                f"ID Number: {person.national_id}. "
                "I need help with"
            )

        whatsapp_number = "263715239711"

        whatsapp_link = (
            f"https://wa.me/{whatsapp_number}"
            f"?text={quote(whatsapp_message)}"
        )

        # Footer
        message += (
            "\n\n━━━━━━━━━━━━━━━━━━\n"
            f"©Credisafe - powered by *Fincheck*\nStatement generated: "
            f"{timezone.now().strftime('%d %b %Y %H:%M')}\n\n"
            "If you believe any information is incorrect or need help, "
            f"please contact us here: \n{whatsapp_link}"
        )
        buttons =[
            {"id":"detailed", "title": "Detailed Statement"},
            {"id":"back", "title": "Back"},
            {"id":"exit", "title": "Exit"}
        ]
        return self.whatsapp.send_interactive_buttons(
            person.phone_number,
            message,
            buttons
        )
    
    def handle_accounting(self, person, message_text):
        if message_text.lower() == "receipting":
            person.user_mode = "receipting"
            person.save(update_fields=["user_mode"])
            return self.handle_receipting(person, message_text)
        elif message_text.lower() == "statement":
            person.user_mode = "statements"
            person.save(update_fields=["user_mode"])
            return self.handle_statements(person, message_text)
        if person.user_mode == 'receipting':
            if message_text.lower() in ['1', '1.', 'receipting']:
                return self.handle_receipting(person, message_text)
        if person.user_mode == 'statements':
            if message_text.lower() in ['2', '2.', 'statement']:
                return self.handle_statements(person, message_text)
        else:
            buttons = [
                {'id': 'receipting', 'title': "Receipting"},
                {'id': 'statement', 'title': 'Statement'},
                {'id': 'exit', 'title': 'Exit'},
            ]
            person.user_mode = "accounting"
            person.save(update_fields=["user_mode"])
            return self.whatsapp.send_interactive_buttons(person.phone_number, "Accounting", buttons)
    
    def handle_borrower_confirmation(self, person, message_text):

        uploader = getattr(person, 'uploader', None)
        if message_text.lower() in ["yes", "y","1"]:
            person.user_status = "otp_setup"
            person.user_mode ="signup"
            person.verification_status = "verified"
            person.save(update_fields=["user_status","user_mode","is_verified","verification_status"])
            message_to_subject = "Your details have been added successfully. Enter a 4-digit pin code for future access eg 1234"
            self.whatsapp.send_message(person.phone_number, message_to_subject)
            # title_two = "Get Credit"
            if uploader:
                if person.is_verified:
                    title_one ="Give Credit"
                else:
                    title_one = "Exit"
                message_to_creditor = f"{person.full_name} - {person.national_id} is now a user on Credi\n\n"
                # self.whatsapp.send_message(uploader.phone_number, message_to_creditor)
                return self.show_main_menu(uploader,welcome_message=message_to_creditor,title_one=title_one)
            return True
        elif message_text.lower() in ["2", "2.", "edit","edit details"]:
            person.user_mode = "edit_profile"
            person.save(update_fields=["user_mode"])
            message =f"What would you like to change? Click '*Select*' to see editing options."
            buttons = [
                {'id': '1', 'title': "Name"},
                {'id': '2', 'title': 'National ID'},
                {'id': '3', 'title': 'DOB'},
                {'id': '4', 'title': 'Gender'},
                {'id': '5', 'title': 'Address'},
                {'id': 'exit', 'title': 'Exit'},
            ]
            sections = [
                {
                    'title': 'What to edit?',
                    'rows': buttons
                }
            ]
            return self.whatsapp.send_interactive_list(person.phone_number, message, sections)
        
        elif message_text.lower() in ["3.", "3","reject"]:
            person.verification_status = "rejected"
            person.is_active=False
            person.user_mode ="addition_aborted"
            person.save(update_fields=["verification_status","user_mode","is_active"])
            message_to_subject = "You rejected adding your details to Credi. Please contact us at 0715239711 if you decided otherwise or if you have any questions."
            self.whatsapp.send_message(person.phone_number, message_to_subject)
            if uploader:
                message_to_creditor = f"{person.full_name} - {person.national_id} rejected adding their details to Credi.\n\n"
                self.whatsapp.send_message(uploader.phone_number, message_to_creditor)
            return True
        else:
            buttons = [
                {'id': '1', 'title': "Yes"},
                {'id': '2', 'title': 'No'},
            ]
            return self.whatsapp.send_interactive_buttons(person.phone_number, "Invalid response. Please click 'yes' or 'no'.", buttons)

    def handle_accept_credit(self, person, message_text):
        pending_contract_to_confirm_id = person.get_session_key("pending_contract_to_confirm_id")
        contract = LendingContract.objects.filter(id=pending_contract_to_confirm_id).first()
        if not contract:
            return self.whatsapp.send_interactive_buttons(person.phone_number, "An error occurred, error code: 101")

        # --- rejection path (unchanged) ---
        if message_text.lower() in ["no", "n", "reject"]:
            contract.status = "rejected"
            contract.save(update_fields=["status"])
            self.whatsapp.send_message(person.phone_number, "Credit has been rejected.")
            self.whatsapp.send_message(
                contract.lender.phone_number,
                f"{person.full_name} - {person.national_id} rejected your credit of "
                f"{contract.currency}{contract.amount}.\n\n"
            )
            return True

        # --- OTP parse ---
        try:
            otp = int(message_text)
        except ValueError:
            buttons =[
                {'id': 'reject', 'title': "Reject"},
                {'id':'back', 'title': 'Back'},
                {'id': 'exit', 'title': 'Exit'},
            ]
            return self.whatsapp.send_interactive_buttons(
                person.phone_number,
                "Invalid response. Please type the pin to accept or click 'reject' to reject.",
                buttons
            )

        if not person.otp_code:
            person.otp_code = otp
            person.save(update_fields=["otp_code"])

        if int(person.otp_code) != otp:
            return self.whatsapp.send_interactive_buttons(person.phone_number, "Wrong code. Please try again.")

        # ------------------------------------------------------------------
        # Borrower accepted. Move the contract out of 'active' and either
        # activate now or hand off to the lender's payment flow.
        # ------------------------------------------------------------------
        contract.status = "awaiting_payment" if settings.CREDIT_ACCEPTANCE_PAYWALL_ENABLED else "active"
        contract.save(update_fields=["status"])

        person.set_session_data("pending_contract_to_confirm_id", None)
        person.user_mode = "welcome"
        person.save(update_fields=["user_mode"])
        buttons =[
            {'id': 'home', 'title': 'Home'},
            {'id': 'exit', 'title': 'Exit'},
        ]
        self.whatsapp.send_interactive_buttons(
            person.phone_number,
            f"You have accepted the credit from {contract.lender.full_name}. You'll see the balances on your home screen once the credit is activated.",
            buttons
        )
        # self.show_main_menu(
        #     person,
        # )

        if settings.CREDIT_ACCEPTANCE_PAYWALL_ENABLED:
            # Notify the lender to pay; start their payment flow.
            return self.request_lender_activation_payment(contract)
        else:
            # Old behaviour: notify lender that the contract is active.
            readable_date = contract.due_date.strftime("%d %B %Y") if contract.due_date else "the agreed date"
            self.whatsapp.send_message(
                contract.lender.phone_number,
                f"{person.full_name}({person.national_id}) has confirmed taking credit "
                f"from you of {contract.currency}{contract.amount} for {contract.credit_type} "
                f"to be repaid on {readable_date}."
            )
            return True
    def request_lender_activation_payment(self, contract):
        """
        Called after the borrower accepts. Sends the lender a message with
        payment method buttons, sets the lender's session/mode.
        """
        from credit.models import ServiceFee
        from .helpers import get_whatsapp_payments_options
        lender = contract.lender
        contract_amount = contract.amount
        currency = contract.currency
        
        amount = max(
                        contract_amount * Decimal("0.0231"),
                        Decimal("1.00")
                    )

        message_to_send=(
            f"{contract.borrower.full_name} ({contract.borrower.national_id}) "
            f"has accepted your credit of {contract.currency}{contract.amount}.\n\n"
            f"To activate the contract, a fee of {currency} {amount} to YALA is required."
            f"Please select a payment method below or reply 'cancel' to cancel."
        )
        get_whatsapp_payments_options(lender, message_to_send)

        lender.user_mode   = 'lender_activation_payment'
        lender.user_status = 'payment_method'
        lender.set_session_data('pending_activation_contract_id', contract.id)
        lender.save(update_fields=["user_mode", "user_status"])
        return True    
    
    def handle_lender_activation_payment(self, person, message_text):
        """
        The lender is paying the activation fee for a contract.
        `person` here is the LENDER (the one who initiated the credit).
        """
        from credit.models import ServiceFee
        
        contract_id = person.get_session_key('pending_activation_contract_id')
        contract = LendingContract.objects.filter(id=contract_id).first()
        if not contract:
            person.user_mode = 'welcome'
            person.user_status = 'welcome'
            person.save(update_fields=['user_mode', 'user_status'])
            return self.whatsapp.send_interactive_buttons(
                person.phone_number,
                "No pending activation payment found. Please start again."
            )

        text = message_text.strip().lower()

        # --- cancel ---
        if text in ('pay_cancel', 'cancel', 'no', 'exit'):
            contract.status = 'cancelled'
            contract.save(update_fields=['status'])
            person.user_mode = 'welcome'
            person.user_status = 'welcome'
            person.save(update_fields=['user_mode', 'user_status'])
            self.whatsapp.send_message(
                person.phone_number,
                "You cancelled the activation payment. The contract has been cancelled."
            )
            self.whatsapp.send_message(
                contract.borrower.phone_number,
                f"{contract.lender.full_name} cancelled the credit activation, so the credit of "
                f"{contract.currency}{contract.amount} was not activated."
            )
            return True

        payment_methods = ['ecocash', 'innbucks', 'omari']

        # --- step 1: pick method ---
        if person.user_status == "payment_method":
            from .helpers import get_whatsapp_payments_options
            if text not in payment_methods:
                return get_whatsapp_payments_options(
                    person,
                    "Please choose a valid payment method.",
                )
            person.user_status = "payment_number"
            person.set_session_data('payment_method', text)
            person.save(update_fields=['user_status'])
            return self.whatsapp.send_interactive_buttons(
                person.phone_number,
                f"You selected {text}. Please enter your *{text}* phone number, "
                f"e.g. 077XXXXXXX."
            )

        # --- step 2: phone number ---
        if person.user_status == "payment_number":
            if len(text) != 10 or not text.isdigit():
                return self.whatsapp.send_interactive_buttons(
                    person.phone_number,
                    "Invalid phone number. Please enter a valid 10-digit number, e.g. 077XXXXXXX."
                )
            method = person.get_session_key('payment_method', 'ecocash')
            person.set_session_data(f'{method}_number', text)
            person.user_status = "inquiry_payment"
            person.save(update_fields=['user_status'])

        # --- step 3: charge the LENDER ---
        method = person.get_session_key('payment_method', 'ecocash')
        payment_phone_number = person.get_session_key(f'{method}_number', person.phone_number)

        try:
            contract_amount = contract.amount
            # amount  = getattr(service, 'amount', settings.CREDIT_ACCEPTANCE_FEE_AMOUNT)
            # amount = max(contract_amount * 0.02, 1.00)
            amount = max(
                contract_amount * Decimal("0.0231"),
                Decimal("1.00")
            )
            currency = getattr(contract, 'currency', settings.CREDIT_ACCEPTANCE_FEE_CURRENCY)
            payment = PaymentService.charge(
                phone_number=payment_phone_number,
                amount=amount,
                currency=currency,
                description=(
                    f"Contract activation fee for {contract.currency}{contract.amount} "
                    f"to {contract.borrower.full_name}"
                ),
                payment_method=method.upper(),
                payer=person,   # <-- lender
                metadata={
                    'kind': 'credit_acceptance_fee',
                    'contract_id': contract.id,
                    'service':"credit_activation",
                },
            )
        except Exception as exc:
            print(f"Error charging lender for activation fee: {exc}")
            self.whatsapp.send_message(
                person.phone_number,
                f"Could not start the payment. Please try again or reply 'cancel'."
            )
            return False

        contract.payment_reference = payment.reference
        contract.status = 'payment_processing'
        contract.save(update_fields=['status', 'payment_reference'])

        person.user_mode = 'welcome'
        person.user_status = 'welcome'
        person.save(update_fields=['user_mode', 'user_status'])

        self.whatsapp.send_message(
            person.phone_number,
            f"A payment prompt of {payment.amount} {payment.currency} for your Credi Enquiry has been sent to {payment_phone_number}."
            f"Please check your phone screen for the {method} pop-up prompt and enter your PIN to approve."
        )
        return True
        
    
    def handle_login(self, person, message_text):
        try:
            otp = int(message_text)
        except ValueError:
            return self.whatsapp.send_message(person.phone_number, "Invalid PIN. Please type your pincode to use Credi.")

        if int(person.otp_code) == otp:

            incoming = (
                WhatsAppMessage.objects.filter(
                    person=person,
                    direction="incoming",
                    content=message_text,
                )
                .order_by("-timestamp")
                .first()
            )

            outgoing = (
                WhatsAppMessage.objects.filter(
                    person=person,
                    direction="outgoing",
                    content=person.otp_code,
                )
                .order_by("-timestamp")
                .first()
            )

            if incoming and incoming.whatsapp_message_id:
                self.whatsapp.delete_message(incoming.whatsapp_message_id)

            if outgoing and outgoing.whatsapp_message_id:
                self.whatsapp.delete_message(outgoing.whatsapp_message_id)

            person.user_mode = "welcome"
            person.save(update_fields=["user_mode"])

            return self.show_main_menu(person)

        return self.whatsapp.send_message(
            person.phone_number,
            "Incorrect PIN. Please try again."
        )
    
    def welcome_user(self, person):
        """Welcome new users and show main menu"""
        if person.is_verified:
            return self.show_main_menu(person)
        if not person.is_verified and person.address:
            self.whatsapp.send_message(person.phone_number, f"Hi {person.full_name}. Your account is currently being reviewed. Stay tuned for updates.")
            return True
        person_last_message = WhatsAppMessage.objects.filter(person=person).order_by('-timestamp').first()
        one_hour_ago = timezone.now() - timedelta(hours=1)
        if person_last_message and person_last_message.timestamp <= one_hour_ago:
            self.whatsapp.send_message(person.phone_number, f"Hi {person.full_name}. Welcome back to Credi. Enter your pin to continue.")
            person.user_mode='login'
            person.save(update_fields=['user_mode'])
            return True
            
        if person.user_mode == 'welcome':
            welcome_message = "Welcome to Credi. You are not yet a user. Please enter your ID number to continue. use format 12345678A90"
            self.whatsapp.send_interactive_buttons(person.phone_number, welcome_message)
        elif person.user_mode =="signup":
            self.whatsapp.send_interactive_buttons(person.phone_number, "Please finish signup to continue.")
    
    def handle_signup(self, person, message_text,media_url=None):
        """Full signup + identity verification flow"""
        from users.services.identity_service import (
            fetch_individual,
            compute_credit_score,
            get_highest_creditor,
        )
        from users.utils.validators import normalize_national_id, is_valid_zim_national_id

        # Accounts on hold cannot proceed until verified
        if person.verification_status == 'hold':
            self.whatsapp.send_message(
                person.phone_number,
                "Your account is currently on hold. You will be notified when your account is verified."
            )
            return False
        
        if person.verification_status == 'manual_review':
            self.whatsapp.send_message(
                person.phone_number,
                "Your account is currently being reviewed. Stay tuned for updates."
            )
            return False
        
        # =========================================================
        # STEP 1: NATIONAL ID
        # =========================================================
        if person.user_status == 'national_id':
            nid = normalize_national_id(message_text)
            if not person.national_id and message_text.lower() in ["hi", "hello", "hie","agree and continue","hey"]:
                welcome_message = (
                    "Welcome to Credi. You are not yet a user. Please enter your ID number to continue.\n\n"
                    "*Why sign up?*\n"
                    "Your account allows Credi to securely gather your credit information from different sources, giving you access to your credit history, loans and accounts in one place.\n"
                    "Once registered, your information will be updated instantly, and you'll be able to give credit or check the credit status of others.\n"
                    "\nIt only takes a moment to get started, reply with your National ID number to continue eg 12345678A09"
                        )
                # buttons =[
                #     {}
                # ]
                self.whatsapp.send_message(person.phone_number, welcome_message)
                return False

            if not is_valid_zim_national_id(nid):
                self.whatsapp.send_interactive_buttons(
                    person.phone_number,
                    "Invalid National ID format. Please put it in the format 12345678A90."
                )
                return False

            data = fetch_individual(nid)
            credit_score, top_creditor = None, None
            if data:
                self.handle_subject_credit_records(person, data)
                credit_score = compute_credit_score(data)
                top_creditor = get_highest_creditor(data.get("claims", []))

            # save base identity
            person.national_id = nid
            person.credit_score = credit_score

            if top_creditor:
                person.oldest_creditor = top_creditor["creditor_name"]
                person.amount_owed = top_creditor["amount"]
                person.currency = top_creditor["currency"]

            person.user_status = 'full_name'

            person.save(update_fields=[
                'national_id',
                'credit_score',
                'oldest_creditor',
                'amount_owed',
                'currency',
                'user_status'
            ])

            self.whatsapp.send_interactive_buttons(
                person.phone_number,
                "Please type your full Firstname and Surname"
            )

            return True

    

        # =========================================================
        # STEP 3: NAME CHECK
        # =========================================================
        elif person.user_status == 'full_name':
            name = message_text.strip().title()
            if not validate_name(name):
                self.whatsapp.send_message(
                    person.phone_number,
                    "Invalid name format. Please use the format Firstname Surname."
                )
                return False

            person.mentioned_name = name
            person.full_name = name
            person.user_status = 'dob'

            person.save(update_fields=[
                'mentioned_name',
                'user_status',
                'full_name'
            ])

            self.whatsapp.send_interactive_buttons(
                person.phone_number,
                "Please add your date of birth in the format DD/MM/YYYY.\n\nFor example:\n30/07/1990"
            )
            return True
        
        # =========================================================
        # STEP 4: DOB CHECK
        # =========================================================
        elif person.user_status =="dob":
            from .helpers import validate_dob
            dob = validate_dob(message_text.strip())
            if not dob:
                self.whatsapp.send_interactive_buttons(
                    person.phone_number,
                    "Invalid date of birth or you must be at least 18 years old. "
                    "Please enter a valid date of birth in DD/MM/YYYY format. "
                    "e.g. 30/06/1990"
                )
                return False

            person.dob = dob
            person.user_status = 'gender'

            person.save(update_fields=[
                'dob',
                'user_status'
            ])
            buttons =[
                {
                    "id": "male",
                    "title": "Male"
                },
                {
                    "id": "female",
                    "title": "Female"
                },
                {
                    "id": "other",
                    "title": "Other"
                }
            ]
            self.whatsapp.send_interactive_buttons(
                person.phone_number,
                "Please select your gender.",
                buttons
            )
            return True
        
        elif person.user_status =="gender":
            if not message_text.strip().lower() in ["male","female","other"]:
                self.whatsapp.send_interactive_buttons(
                    person.phone_number,
                    "Invalid option selected. Please reply with your gender: 'male', 'female' or 'other'"
                )
                return False
            person.gender = message_text.strip()
            person.user_status = 'add_address'
            

            person.save(update_fields=[
                'gender',
                'user_status'
            ])

            self.whatsapp.send_interactive_buttons(
                person.phone_number,
                "Please add residential address in the format: street, suburb, city, country.\n\nFor example:\n12 Grade close, Ascot, Bulawayo"
            )
            return True
        
        # =========================================================
        # STEP 6: ADDRESS CHECK
        # =========================================================
        elif person.user_status == 'add_address':
            address = message_text.strip()
            if not validate_address(address):
                self.whatsapp.send_interactive_buttons(
                    person.phone_number,
                    "Invalid address format. Please use the format: street/house number/village, suburb/district, city/town, country.\n\nFor example:\n1. 12 Grade close, Winston Park, Marondera\n2. Sadza village, Ward 20, Chivhu"
                )
                return False

            person.address = address
            person.user_status = 'verify_details'

            person.save(update_fields=[
                'address',
                'user_status'
            ])
            
            name = getattr(person, 'full_name', 'N/A')
            national_id = getattr(person, 'national_id', 'N/A')
            address = getattr(person, 'address', 'N/A')
            mobile_number = getattr(person, 'phone_number', 'N/A')
            message_to_send = (
                "*Confirm details*\n\n"
                f"Name: {name}\n"
                f"Date of Birth: {person.dob.strftime('%d/%m/%Y') if person.dob else 'N/A'}\n"
                f"Gender: {person.gender}\n"
                f"ID Number: {national_id}\n"
                f"Address: {address}\n" 
                f"Mobile Number: {mobile_number}"
            )
            sections = [
                {
                    "title": "Confirmation Options",
                    "rows": [
                        {"id": "1", "title": "Confirm"},
                        {"id": "2", "title": "Edit"},
                        {"id": "3", "title": "Cancel"},
                        {"id": "back", "title": "Back"},
                        {"id": "exit", "title": "Exit"}
                    ]
                }
            ]

            return self.whatsapp.send_interactive_list(
                to_number=person.phone_number,
                body_text=message_to_send,
                sections=sections,
                button_text="Choose Action",
                footer_text="Please select an option."
            )

            
        
        # =========================================================
        # STEP 5: EDITING PROFILE
        # =========================================================

        elif person.user_mode == "edit_profile":
            if message_text.lower() == 'name':
                person.user_status = "edit_full_name"
                person.user_mode = "signup"
                person.save(update_fields=['user_status','user_mode'])
                self.whatsapp.send_interactive_buttons(person.phone_number, "Please type your full Firstname and Surname")
                return True
            elif message_text.lower() == 'id number':
                person.user_status = "edit_national_id"
                person.user_mode = "signup"
                person.save(update_fields=['user_status','user_mode'])
                self.whatsapp.send_interactive_buttons(person.phone_number, "Please type your National ID number")
                return True
            elif message_text.lower() == 'address':
                person.user_status = "edit_address"
                person.user_mode = "signup"
                person.save(update_fields=['user_status','user_mode'])
                self.whatsapp.send_interactive_buttons(person.phone_number, "Please add residential address in the format: street/house number, suburb, city, country.\n\nFor example:\n12 Churchill Ave, Alex Park, Harare")
                return True
            elif message_text.lower()=='dob':
                person.user_status = "edit_dob"
                person.user_mode = "signup"
                person.save(update_fields=['user_status','user_mode'])
                self.whatsapp.send_interactive_buttons(person.phone_number, "Please add your date of birth in the format DD/MM/YYYY.\n\nFor example:\n30/07/1990")
                return True
            elif message_text.lower()=='gender':
                person.user_status = "edit_gender"
                person.user_mode = "signup"
                person.save(update_fields=['user_status','user_mode'])
                buttons =[
                    {'id': 'male', 'title': 'Male'},
                    {'id': 'female', 'title': 'Female'},
                    {'id': 'other', 'title': 'Other'},
                ]
                self.whatsapp.send_interactive_buttons(person.phone_number, "Please select your gender.", buttons)
                return True
            else:
                self.whatsapp.send_interactive_buttons(person.phone_number, "Invalid option. please choose one of the listed options above")
                return False
        
        elif person.user_status == 'edit_full_name':
            name = message_text.strip().title()
            if not len(name.split(" ")) < 2 or len(name) <5:
                self.whatsapp.send_interactive_buttons(
                    person.phone_number,
                    "Invalid name format. Please use the format Firstname Surname."
                )
                return False
            person.full_name = name
            person.user_status = 'verify_details'
            person.save(update_fields=['full_name','user_status'])
            buttons =[
                {'id': '1', 'title': 'Confirm'},
                {'id': '2', 'title': 'Edit'},
                {'id': '3', 'title': 'Exit'},
            ]
            self.whatsapp.send_interactive_buttons(person.phone_number, "Name updated successfully, Confirm if everything else is correct.", buttons)
            return True

        elif person.user_status == 'edit_national_id':
            nid = message_text.strip()
            if not is_valid_zim_national_id(nid):
                self.whatsapp.send_interactive_buttons(
                    person.phone_number,
                    "Invalid National ID format. Please put it in the format 12345678A90."
                )
                return False
            person.national_id = nid
            person.user_status = 'verify_details'
            person.save(update_fields=['national_id','user_status'])
            buttons =[
                {'id': '1', 'title': 'Confirm'},
                {'id': '2', 'title': 'Edit'},
                {'id': '3', 'title': 'Exit'},
            ]
            self.whatsapp.send_interactive_buttons(person.phone_number, "National ID updated successfully, Confirm if everything else is correct.", buttons)
            return True

        elif person.user_status == 'edit_address':
            address = message_text.strip()
            if not len(address.split(",")) < 4 or len(address) < 5:
                self.whatsapp.send_interactive_buttons(
                    person.phone_number,
                    "Invalid address format. Please use the format: street/house number/village, suburb/district, city/town, country.\n\nFor example:\n1. 12 Grade close, Winston Park, Marondera\n2. Sadza village, Ward 20, Chivhu"
                )
                return False
            person.address = address
            person.user_status = 'verify_details'
            person.save(update_fields=['address','user_status'])
            buttons =[
                {'id': '1', 'title': 'Confirm'},
                {'id': '2', 'title': 'Edit'},
                {'id': '3', 'title': 'Exit'},
            ]
            self.whatsapp.send_interactive_buttons(person.phone_number, "Address updated successfully, Confirm if everything else is correct.", buttons)
            return True

        elif person.user_status =='edit_dob':
            from .helpers import validate_dob
            dob = validate_dob(message_text.strip())
            if not dob:
                self.whatsapp.send_interactive_buttons(
                    person.phone_number,
                    "Invalid date of birth or you must be at least 18 years old. "
                    "Please enter a valid date of birth in DD/MM/YYYY format. "
                    "e.g. 30/06/1990"
                )
                return False

            person.dob = dob
            person.user_status = 'verify_details'
            person.save(update_fields=['dob','user_status'])
            buttons = [
                {'id': '1', 'title': 'Confirm'},
                {'id': '2', 'title': 'Edit'},
                {'id': '3', 'title': 'Exit'},
                
            ]
            self.whatsapp.send_interactive_buttons(person.phone_number, "Date of Birth updated successfully, Confirm if everything else is correct.", buttons)
            return True
        
        elif person.user_status =="edit_gender":
            person.gender = message_text.strip().lower()
            person.user_status = 'verify_details'
            person.save(update_fields=['gender','user_status'])
            buttons =[
                {'id': '1', 'title': 'Confirm'},
                {'id': '2', 'title': 'Edit'},
                {'id': '3', 'title': 'Exit'},
            ]
            self.whatsapp.send_interactive_buttons(person.phone_number, "Gender updated successfully, Confirm if everything else is correct.", buttons)
            return True
        
        # =========================================================
        # STEP 6: VERIFY DETAILS
        # =========================================================
        elif person.user_status in ['verify_details','id_image']:
            if person.user_status =='id_image' and not "[Image]" in message_text:
                self.whatsapp.send_message(person.phone_number, "Please send a picture of your ID card")
                return True
            if "[Image]" in message_text:
                from chatbot.id_verification import verify_id_from_image

                if person.user_status=='id_image':
                    result = verify_id_from_image(person)
                    prefix =''
                    if result["auto_verified"]:
                        prefix = "✅ Your ID has been verified. "
                        
                    if not person.otp_code:
                        person.user_status = "otp_setup"
                        person.save(update_fields=['user_status'])
                        return self.whatsapp.send_message(person.phone_number, f"{prefix}Please enter a 4-digit pin code for future access.")
                    return self.whatsapp.send_message(person.phone_number, "We received your image, stay tuned for account verification updates.")
                        
                else:
                    if person.is_verified:
                        # self.whatsapp.send_message(person.phone_number, "You're now a Credi user.")
                        self.show_main_menu(person)
                        if uploader :=person.uploader:
                            buttons =[
                                {"id":"1","title":"Give Credit"},
                                {"id":"2","title":"Exit"}
                            ]
                            self.whatsapp.send_interactive_buttons(uploader.phone_number, f"{person.full_name} is now a Credi user, what would you like to do next?")
                            return True
                    person.user_status='id_image'
                    person.save(update_fields=['user_status'])
                    return self.whatsapp.send_message(person.phone_number, "Got it, now send a picture of your national ID")
                    
            if person.user_status == 'verify_details':
                        
                if message_text.lower() in ["confirm", "yes","1."]:
                    
                    return self.whatsapp.send_message(
                        person.phone_number,
                        "Please take a selfie and send the image to us for verification."
                    )
                
                elif message_text == '2' or message_text.lower() in ["edit", "no","2."]:
                    person.user_mode = "edit_profile"
                    person.save(update_fields=['user_mode'])
                    message = "What do you want to edit?"
                    buttons = [
                        {'id': '1', 'title': 'Name'},
                        {'id': '2', 'title': 'ID Number'},
                        {'id': '3', 'title': 'Address'},
                        {'id':'4','title':"DOB"},
                        {'id':'5','title':"Gender"},
                        {'id': 'back', 'title': 'Back'},
                        {'id': 'exit', 'title': 'Exit'},
                    ]
                    sections =[{
                        "title": "Edit Options",
                        "rows": buttons
                    }]
                    self.whatsapp.send_interactive_list(to_number=person.phone_number,body_text= message, sections=sections, button_text="Choose Action", footer_text="Please select an option.")
                    return True
                elif message_text == '3' or message_text.lower() in ["exit", "quit", "q","cancel"]:
                    self.whatsapp.send_message(person.phone_number, "Signup has been cancelled.")
                    return True
                else:
                    self.whatsapp.send_message(person.phone_number, "Invalid option. Please try again.")
                    return True
        
        # =========================================================
        # STEP 7: OTP SETUP
        # =========================================================
        elif person.user_status == 'otp_setup':
            import time
            if not self.is_valid_pin(message_text):
                self.whatsapp.send_message(person.phone_number, "Invalid pin code format. Please pick 4 numbers only e.g 1234")
                return False
            person.otp_code = message_text
            person.user_status = "completed"
            person.user_mode = "welcome"
            # person.is_verified = True
            # person.verification_status='verified'
            person.save(update_fields=['otp_code', 'user_status', 'user_mode', 'is_verified', 'verification_status'])
            if not person.is_verified:
                self.whatsapp.send_message(person.phone_number, "Pin code set successfully! Please remember it for future access. \n\nStay tuned for account verification updates.")
            else:
                self.show_main_menu(person)
            # time.sleep(5)
            last_message = (
                WhatsAppMessage.objects.filter(
                    person=person,
                    direction="incoming",
                    content=message_text,
                )
                .order_by("-timestamp")
                .first()
            )
            if last_message:
                message_id = last_message.whatsapp_message_id
                print("Message ID:", message_id)
                self.whatsapp.delete_message(message_id)
        return True
    def is_valid_pin(self, pin):
        return re.match(r'^\d{4}$', pin)
    
    def handle_credit_check(self, person, message_text):
        """Handle credit check flow with API integration"""
        from users.services.identity_service import fetch_individual, compute_credit_score, get_highest_creditor
        from users.utils.validators import normalize_national_id, is_valid_zim_national_id
        require_otp=True
        if message_text.lower() =="give credit":
            require_otp=False
        # Check if user is verified
        if not person.is_verified:
            response = "🔒 *Verification Required* 🔒\n\n"
            response += "You need to be verified before credit status Checking.\n"
            response += "Please wait while we verify your details."
            self.whatsapp.send_message(person.phone_number, response)
            return self.show_main_menu(person)
        
        if person.user_status == 'borrower_id':
            # Validate national ID format
            nid = normalize_national_id(message_text)
            
            if not is_valid_zim_national_id(nid):
                response = "❌ Invalid ID number format. Please enter a valid ID (e.g. 12345678A90)\n\n> click exit to return to main menu"

                self.whatsapp.send_interactive_buttons(person.phone_number, response)
                return False
            
            # Store the borrower's national ID
            person.set_session_data('borrower_national_id', nid)
            person.user_status = 'fetching_borrower_data'
            person.save()
            # Show loading message
            self.whatsapp.send_typing_indicator(person.phone_number)
            
            # Check if person exists in DB first
            borrower_ob = Person.objects.filter(national_id=nid).first()

            if person.messages.filter(content__iexact="give credit",timestamp__date=timezone.now().date()).exists() and (borrower_ob and borrower_ob.uploader == person and borrower_ob.created_at.date() == timezone.now().date()):
                require_otp=False
            
            # Fetch data from API
            try:
                    # Person exists in API
                if not borrower_ob:
                    # Person not found in API or DB - create new record
                    return self.handle_new_borrower(person, nid)
                    
                api_data = fetch_individual(nid)
                if api_data:
                    self.handle_existing_borrower(person, api_data, nid, borrower_ob)
                if not borrower_ob.is_verified and borrower_ob.address:
                    response = "This person is not yet verified, wait for verification updates\nRegards,\nCrediSafe"
                    self.whatsapp.send_message(person.phone_number, response)
                    return True
                if person.verification_status == 'rejected':
                    response = "This person rejected using Credi services."
                    self.whatsapp.send_message(person.phone_number, response)
                    return True
                if person.get_session_key('direct_lending'):
                    return self.initiate_credit_check(person, borrower_ob,require_otp=False)
                if not borrower_ob.address:
                    person.user_mode="borrower_signup"
                    person.user_status="borrower_address"
                    return self.handle_new_borrower(person, nid)
                return self.initiate_credit_check(person, borrower_ob,require_otp=require_otp)
                        
            except Exception as e:
                print(f"API fetch error: {str(e)}")
                # If API fails but person exists in DB, use DB data
                if borrower_ob:
                    print("API failed, but person exists in DB. Using existing data.")
                    person.set_session_data('borrower_id', borrower_ob.id)
                    person.user_status = 'borrower_full_name'
                    person.save()
                    
                    response = f"✅ Found: {borrower_ob.full_name}\n\nPlease enter their phone number for verification: {e}"
                    self.whatsapp.send_interactive_buttons(person.phone_number, response)
                    return True
                else:
                    response = "❌ Error fetching credit data. Please try again later. CRC-101"
                    self.whatsapp.send_message(person.phone_number, response)
                    return self.show_main_menu(person)
        
        elif person.user_status == 'fetching_borrower_data':
            # This state is handled above, but keep for safety
            return self.handle_credit_check(person, message_text)
        
        elif person.user_status == 'otp_confirmation':
            # Verify OTP
            credit_check_id = person.get_session_key('current_credit_check_id')
            try:
                credit_check = CreditCheck.objects.get(id=credit_check_id)
                
                if credit_check.is_expired():
                    response = "❌ OTP has expired. Please start over."
                    self.whatsapp.send_interactive_buttons(person.phone_number, response)
                    return self.show_main_menu(person)
                
                if credit_check.otp_code == message_text.strip():
                    credit_check.status = 'verified'
                    credit_check.otp_verified_at = timezone.now()
                    credit_check.save()
                    
                    credit_history = self.get_credit_history(credit_check.subject)
                    credit_check.credit_history_snapshot = credit_history
                    credit_check.status = 'completed'
                    credit_check.checked_at = timezone.now()
                    credit_check.save()
                    
                    CreditCheckAudit.objects.create(
                        credit_check=credit_check,
                        action='credit_viewed',
                        details={'method': 'otp_verified'},
                        performed_by_phone=person.phone_number
                    )
                    response = self.format_credit_report(credit_check.subject, credit_history)
                    self.whatsapp.send_message(person.phone_number, response)
                    time.sleep(3)
                    subject_name = credit_check.subject.full_name
                    subject_national_id = credit_check.subject.national_id
                    response = f"Would you like to give credit to {subject_name} - {subject_national_id}?\n\n"
                    buttons = [
                                {'id': 'lend_money', 'title': 'Yes'},
                                {'id': 'no', 'title': 'No'},
                                # {'id': 'settle_debt', 'title': '✅ Settle Debt'}
                            ]
                    self.whatsapp.send_interactive_buttons(person.phone_number, response, buttons)
                    # self.whatsapp.send_message(person.phone_number, response)
                    person.set_session_data('pending_credit_check', credit_check.id)
                    person.user_status = 'offer_lending'
                    person.save()
                    return True
                    
                else:
                    response = "❌ Invalid PIN. Please try again \n\n> reply exit to return to main menu"
                    self.whatsapp.send_interactive_buttons(person.phone_number, response)
                    return False
                    
            except CreditCheck.DoesNotExist:
                response = "Session expired. Please start over."
                self.whatsapp.send_message(person.phone_number, response)
                return self.show_main_menu(person)
        
        elif person.user_status == 'offer_lending':
            if message_text.lower() in ['yes', 'y','sure']:
                credit_check_id = person.get_session_key('pending_credit_check')
                credit_check = CreditCheck.objects.filter(id=credit_check_id).first()
                if not credit_check:
                    response = "Session expired. Please start over."
                    self.whatsapp.send_interactive_buttons(person.phone_number, response)
                    return self.show_main_menu(person)
                subject_name = credit_check.subject.full_name
                subject_national_id = credit_check.subject.national_id
                response = f"Which currency is credit to {subject_name} - {subject_national_id} ?"
                buttons = [
                            {'id': 'usd', 'title': 'USD'},
                            {'id': 'rand', 'title': 'Rand'},
                            {'id': 'zwl', 'title': 'ZWL'},
                            {'id': 'back', 'title': 'Back'},
                            {'id': 'exit', 'title': 'Exit'}
                        ]
                sections =[{
                    "title": "Currency Options",
                    "rows": buttons
                }]
                self.whatsapp.send_interactive_list(
                    to_number=person.phone_number,
                    body_text=response,
                    sections=sections,
                    button_text="Select Currency"
                )
                person.user_mode = 'lend_money'
                person.user_status = 'enter_credit_currency'
                person.set_session_data('lending_borrower_id', credit_check.subject.id)
                person.save()
                
                # self.whatsapp.send_message(person.phone_number, response)
                return True
            else:
                return self.show_main_menu(person)
        
        person.user_mode = 'credit_check'
        person.user_status = 'borrower_id'
        if message_text.lower() =='give credit':
            person.set_session_data('direct_lending', True)
        person.save()
        
        buttons =[
            {'id': 'exit', 'title': 'Exit'}
        ]
        
        return self.whatsapp.send_interactive_buttons(person.phone_number, "Please enter ID Number of individual to check here in the format 12345678A90", buttons)
    
    def handle_existing_borrower(self, person, api_data, national_id, borrower=None):
        """Handle borrower that exists in API"""
        from users.services.identity_service import compute_credit_score, get_highest_creditor
        
        individual = api_data.get("individual", {})
        api_full_name = f"{individual.get('firstname','')} {individual.get('surname','')}".strip()
        api_phone = individual.get("mobile")
        credit_score = compute_credit_score(api_data)
        top_creditor = get_highest_creditor(api_data.get("claims", []))
        
        # Check if person already exists in our system
        if borrower is None:
            borrower = Person.objects.filter(national_id=national_id).first()
        
        if borrower:
            # Update existing record with latest API data
            # borrower.full_name = api_full_name
            borrower.credit_score = credit_score
            borrower.old_phone_number = api_phone
            if top_creditor:
                borrower.oldest_creditor = top_creditor["creditor_name"]
                borrower.amount_owed = top_creditor["amount"]
                borrower.currency = top_creditor["currency"]
            borrower.save()
            print(f"Updated existing borrower: {borrower.full_name}")

        # else:
        #     # Create new person record (not verified yet)
        #     borrower = Person.objects.create(
        #         national_id=national_id,
        #         full_name=api_full_name,
        #         phone_number=api_phone or '',
        #         credit_score=credit_score,
        #         old_phone_number=api_phone,
        #         is_verified=False,
        #         verification_status='pending',
        #         user_mode='welcome',
        #         user_status='welcome'
        #     )
            
            if top_creditor and borrower:
                borrower.oldest_creditor = top_creditor["creditor_name"]
                borrower.amount_owed = top_creditor["amount"]
                borrower.currency = top_creditor["currency"]
                borrower.save()
                
        return self.handle_subject_credit_records(borrower, api_data)
        
    def handle_subject_credit_records(self, person, api_data):
        from users.services.identity_service import (
            fetch_individual,
            compute_credit_score,
            get_highest_creditor,
            similarity,
            normalize_phone,
            phone_match_score,
        )
        if person is None:
            self.handle_new_borrower(person, message_text='')
        
        if not api_data:
            return False
        amount_owed = 0
        currency = "USD"
        api_data_summary = api_data.get("summary", {})
        oldest_creditor = get_highest_creditor(api_data.get("claims", []))
        if oldest_creditor:
            amount_owed = oldest_creditor["amount"]
            currency = oldest_creditor["currency"]
        person_credit_history = CreditHistory.objects.filter(person=person).first()
        if not person_credit_history and person:
            credit_score = compute_credit_score(api_data)
            if credit_score >= 800:
                default_risk = 'high'
            elif credit_score >= 600:
                default_risk = 'medium'
            else:
                default_risk = 'low'
            CreditHistory.objects.create(
                person=person,
                credit_score=credit_score,
                total_borrowed=amount_owed,
                total_repaid=0,
                outstanding_balance=amount_owed,
                default_risk=default_risk,
                total_claims=api_data_summary.get("claims_count", 0),
                total_courts = api_data_summary.get("court_cases_count", 0),
            )
            return True
        else:
            person_credit_history.total_claims = api_data_summary.get("claims_count", 0)
            person_credit_history.total_courts = api_data_summary.get("court_cases_count", 0)
            person_credit_history.save()
        return True
    
    
    def handle_new_borrower(self, person, message_text=''):
        """Handle new borrower not found in API"""
        borrower_id = person.session_data.get('borrower_national_id',None)
        borrower_ob = Person.objects.filter(
                            national_id=borrower_id,
                        ).first()
        full_name = getattr(borrower_ob, 'full_name', 'Person')
        
        if person.user_status == 'borrower_full_name':
            full_name = message_text.strip()
            if not validate_name(full_name):
                response = "Please type their Full Name and Surname eg: John Doe"
                self.whatsapp.send_interactive_buttons(person.phone_number, response)
                return False
            new_borrower, created = Person.objects.get_or_create(
                national_id=borrower_id,
                defaults={
                    'uploader': person,
                    'full_name': full_name,
                    'mentioned_name': full_name,
                }
            )
            person.user_status = 'borrower_gender'
            person.save(update_fields=['user_status'])
            buttons =[
                {
                    "id": "male",
                    "title": "Male"
                },
                {
                    "id": "female",
                    "title": "Female"
                },
                {
                    "id": "other",
                    "title": "Other"
                }
            ]
            self.whatsapp.send_interactive_buttons(
                person.phone_number,
                f"Please select {full_name}'s gender.",
                buttons
            )
            return True
            
        
        elif person.user_status =='borrower_gender':
            if message_text.lower() not in ["male","female","other"]:
                self.whatsapp.send_interactive_buttons(
                    person.phone_number,
                    "Invalid gender selected. Please try again from the given options."
                )
                return False
            
            if borrower_ob:
                borrower_ob.gender = message_text.lower()
                borrower_ob.save(update_fields=['gender'])
            
            person.user_status = 'borrower_dob'
            person.save(update_fields=['user_status'])
            message = f"Please type {full_name}'s date of birth in DD/MM/YYYY format. e.g. 30/06/1990"
            self.whatsapp.send_interactive_buttons(person.phone_number, message)
            return True
            
        
        elif person.user_status == 'borrower_dob':
            from .helpers import validate_dob
            dob = validate_dob(message_text.strip())
            if not dob:
                self.whatsapp.send_interactive_buttons(
                    person.phone_number,
                    f"Invalid date of birth or {borrower_ob.full_name} be at least 18 years old. "
                    "Please enter a valid date of birth in DD/MM/YYYY format. "
                    "e.g. 30/06/1990"
                )
                return False

            if borrower_ob:
                borrower_ob.dob = dob
                borrower_ob.save(update_fields=['dob'])
            
            person.user_status = 'borrower_address'
            person.save(update_fields=['user_status'])
            message = f"Please type address for {full_name} in the format;\n\n1. 12 Grade close, Winston Park, Marondera\n2. Sadza village, Ward 20, Chivhu"
            self.whatsapp.send_interactive_buttons(person.phone_number, message)
            return True
        
        elif person.user_status == 'borrower_address':
            if not validate_address(message_text):
                response = "Invalid address format. Please use the format: street/house number/village, suburb/district, city/town, country.\n\nFor example:\n1. 12 Grade close, Winston Park, Marondera\n2. Sadza village, Ward 20, Chivhu"
                self.whatsapp.send_interactive_buttons(person.phone_number, response)
                return False

            if borrower_ob:
                borrower_ob.address = message_text.strip()
                borrower_ob.save()
            
            person.user_status = 'borrower_phone'
            person.save()
            message = f"Please type mobile number for {full_name} in the format; 0771234567"
            self.whatsapp.send_interactive_buttons(person.phone_number, message)
            return True
        
        elif person.user_status == 'borrower_phone':
            from chatbot.validators import is_valid_zimbabwe_phone
            phone_number = message_text.strip()
            if not is_valid_zimbabwe_phone(phone_number):
                response = "*Invalid mobile number*.\nPlease type mobile number in the format; 0771234567\n\n> reply exit to return to main menu"
                self.whatsapp.send_interactive_buttons(person.phone_number, response)
                return False
            if borrower_ob:
                if phone_number.startswith('07'):
                    phone_number = phone_number.replace('07', '2637', 1)
                borrower_ob.phone_number = phone_number
                borrower_ob.save()
            person.user_status = 'verify_borrower_details'
            person.save()
            borrower_name = getattr(borrower_ob, 'full_name', 'N/A')
            borrower_national_id = getattr(borrower_ob, 'national_id', 'N/A')
            borrower_phone = getattr(borrower_ob, 'phone_number', 'N/A')
            borrower_address = getattr(borrower_ob, 'address', 'N/A')
            borrower_details =(
                f"You have added the individual;\n{borrower_name}\n"
                f"*National ID*: {borrower_national_id}\n"
                f"*Mobile Number*: {borrower_phone}\n"
                f"*Address*: {borrower_address}\n\n"
            )
            buttons = [
                {'id': 'confirm', 'title': 'Confirm'},
                {'id': 'edit', 'title': 'Edit Details'},
                {'id': 'exit', 'title': 'Exit'},
                ]
            self.whatsapp.send_interactive_buttons(person.phone_number, borrower_details, buttons)
            # self.whatsapp.send_message(person.phone_number, borrower_details)
            return True
        
        elif person.user_status =='verify_borrower_details':
            if "[Image]" in message_text:
                self.whatsapp.send_interactive_buttons(person.phone_number, f"Image received. Please wait while {borrower_ob.full_name} verify the details.")
                borrower_ob.user_mode = 'borrower_confirmation'
                borrower_ob.is_verified=True
                borrower_ob.needs_manual_review=True
                borrower_ob.save(update_fields=['user_mode','is_verified','needs_manual_review'])

                subject_details = (
                    f"Hi {full_name}.\nDo you accept addition of your details below to Credi as a user?\n\n"
                    f"Name: {borrower_ob.full_name}\n"
                    f"Date of Birth: {borrower_ob.dob.strftime('%d/%m/%Y') if borrower_ob.dob else 'N/A'}\n"
                    f"Gender: {borrower_ob.gender}\n"
                    f"ID Number: {borrower_ob.national_id}\n"
                    f"Address: {borrower_ob.address}\n"
                    f"Mobile Number: {borrower_ob.phone_number}\n\n"
                    f"Your details have been added by {person.full_name}\n"
                    "\nAccepting will allow you to see your credit information, loans, blacklists, court records, and more. You can also give credit to others with confidence.\n\n"
                )
                buttons = [
                        {'id': 'yes', 'title': 'Yes'},
                        {'id': 'edit', 'title': 'Edit Details'},
                        {'id': 'reject', 'title': 'Reject'},
                        ]
                self.whatsapp.send_interactive_buttons(to_number=borrower_ob.phone_number,text=subject_details,buttons=buttons,header_text=None,footer_text="Accept to manage your credit and lend with confidence.")
                return True
            if message_text.lower() in ["1", "yes","1.","confirm"]:
                
                message = f"Information saved successfully, please send a picture of {full_name}'s National ID card.\n >You are required to verify that {full_name} is the real owner of the ID they've shown you."
                self.whatsapp.send_message(person.phone_number, message)
                
                try:
                    from users.services.identity_service import (
                                fetch_individual,
                            )
                    data = fetch_individual(borrower_id)
                    self.handle_subject_credit_records(borrower_ob, data)
                    print("subject data updated from api.... after adder verified subject..")
                except:
                    pass
                return True
            elif message_text.lower() in ["2", "edit","2.","edit details"]:
                person.user_mode = 'edit_borrower'
                person.save()
                message = "What information would you like to edit?\n"
                buttons = [
                    {'id': 'name', 'title': 'Full Name'},
                    {'id': 'edit', 'title': 'Phone Number'},
                    {'id': 'exit', 'title': 'Address'},
                    ]
                self.whatsapp.send_interactive_buttons(person.phone_number, message, buttons)
                # self.whatsapp.send_message(person.phone_number, message)
                
                return True
            elif message_text.lower() in ["3", "main menu","3."]:
                return self.show_main_menu(person)
            elif message_text.lower() in ["4", "exit","4."]:
                return self.show_main_menu(person)
        
        if message_text.lower() in ["2", "no","2."]:
            return self.show_main_menu(person)
        elif message_text.lower() in ["1", "yes","1."]:
            person.user_status = 'borrower_full_name'
            person.save(update_fields=['user_status'])
            if borrower_id:
                message = f"ID Number {borrower_id} \n Please type Full Name and Surname eg John Doe or John Bob Doe"
            else:
                message ="Please type Full Name and Surname eg John Doe or John Bob Doe"
            self.whatsapp.send_interactive_buttons(person.phone_number, message)
            return True

        person.user_mode = 'borrower_signup'
        person.save()
        
        response = "That ID number was not found as a user in the database.\nWould you like to add the individual?\n"
        buttons = [
            {'id': 'yes', 'title': 'Yes'},
            {'id': 'no', 'title': 'No'},
            {'id': 'exit', 'title': 'Exit'},
        ]
        self.whatsapp.send_interactive_buttons(person.phone_number, response, buttons)
        # self.whatsapp.send_message(person.phone_number, response)
        return True
    
    
    def handle_offer_service(self, person, message_text):
        """Handle offer service mode"""
        normalized = message_text.lower().strip()
        if normalized in ['1', 'lend money', 'lend', 'check credit status', 'lend_money']:
            person.user_mode = 'credit_check'
            person.user_status = 'borrower_id'
            person.save()
            
            # response = "🔍 *Credit Check* 🔍\n\n"
            # response += "________________________________\n"
            # response += "Example: 63-1234567A12 or 12345678A90"
            # response += "\n\nreply exit, or q to return to main menu"
            response = "Please enter the ID Number like 12345678A90\n"
            buttons =[
                {'id': 'back', 'title': 'Back'},
                {'id': 'exit', 'title': 'Exit'}
            ]
            footer_text = "click *back* to return to main menu or *exit* to quit"
            
            return self.whatsapp.send_interactive_buttons(person.phone_number, response, buttons,None,footer_text)
            
        elif normalized in ['2', 'usd', 'track', 'rand', 'zwl']:
            return self.handle_track_lended(person, None)
            
        elif normalized in ['3', 'settle debt', 'settle', '✅ settle debt', 'settle_debt']:
            person.user_mode = 'settle_debt'
            person.user_status = 'awaiting_settlement'
            person.save()
            
            active_loans = LendingContract.objects.filter(
                lender=person,
                status='active'
            )
            
            if active_loans.exists():
                response = "📋 *Your Active Loans* 📋\n\n"
                for loan in active_loans:
                    response += f"🆔 Loan ID: {loan.id}\n"
                    response += f"👤 Borrower: {loan.borrower.full_name}\n"
                    response += f"💰 Amount: ${loan.amount}\n"
                    response += f"📅 Due: {loan.due_date.strftime('%Y-%m-%d')}\n"
                    response += "─" * 20 + "\n"
                
                response += "\nEnter the Loan ID to mark as settled:"
                self.whatsapp.send_message(person.phone_number, response)
            else:
                response = "📭 You have no active loans."
                self.whatsapp.send_message(person.phone_number, response)
                return self.show_main_menu(person)
        else:
            return self.show_main_menu(person)
        
        return True

    def handle_lend_money(self, person, message_text):
        """Handle lending money flow"""
        current_lending_contract_id = person.get_session_key('current_lending_contract_id')
        contract = LendingContract.objects.filter(id=current_lending_contract_id).first()
        borrower_id = person.get_session_key('borrower_national_id')
        
        borrower = Person.objects.filter(national_id=borrower_id).first()
        subject_name = getattr(borrower, 'full_name', 'The borrower')
        subject_national_id = getattr(borrower, 'national_id', 'N/A')
        message_text = message_text.lower().strip()
        
        if person.user_status == 'enter_credit_currency':
            if not message_text in ['usd', 'rand','zwl','1','2','3']:
                response = "❌ Invalid currency. Please enter the valid option: 1,2 or 3."
                self.whatsapp.send_message(person.phone_number, response)
                return False
            # Check if borrower is verified
            if not borrower.is_verified:
                response = "❌ Cannot lend to unverified person.\n\n"
                response += f"{borrower.full_name} needs to verify their account first."
                return self.whatsapp.send_message(person.phone_number, response)
                
            if message_text in ['1','usd']:
                currency = 'usd'
            elif message_text in ['2','rand']:
                currency = 'rand'
            elif message_text in ['3','zwl']:
                currency = 'zwl'
            # Create lending contract
            contract = LendingContract.objects.create(
                    lender=person,
                    borrower=borrower,
                    currency=currency,
                    status='inactive',
                    amount=0,
                    due_date=timezone.now() + timedelta(days=30)
                )
            person.set_session_data('current_lending_contract_id', contract.id)
            person.user_status = 'lend_amount'
            person.save()
            response = "Enter Credit Amount:"
            self.whatsapp.send_message(person.phone_number, response)
            return True
        
        if person.user_status == 'lend_amount':
            try:
                if not isinstance(float(message_text), float):
                    self.whatsapp.send_message(person.phone_number, "❌ Invalid amount. Please enter a valid number.")
                    return False
                amount = float(message_text)
                if amount <= 0:
                    self.whatsapp.send_message(person.phone_number, "❌ Invalid amount. Please enter a positive number.")
                    return False
                
                # Create lending contract
                if contract:
                    contract.amount = amount
                    contract.save()
                response = "Click '*Credit Type*' below to select the credit type:\n\n"
                buttons =[
                    {'id': '1', 'title': 'Cash'},
                    {'id': '2', 'title': 'Goods'},
                    {'id': '3', 'title': 'Service'},
                    {'id': '4', 'title': 'Loan'},
                    # {'id': '5', 'title': 'Mukando'}
                    ]
                sections = [{
                            'title': 'Select Credit Type',
                            'rows': buttons
                        }]
                
                self.whatsapp.send_interactive_list(
                    person.phone_number, response, sections, "Credit Type")
                person.user_status = 'enter_credit_type'
                person.save()
                return True
                
            except ValueError:
                response = "❌ Invalid amount. Please enter a valid number (e.g., 100.50):"
                self.whatsapp.send_message(person.phone_number, response)
                return False
            except Person.DoesNotExist:
                response = "❌ Borrower not found. Please start over."
                self.whatsapp.send_message(person.phone_number, response)
                return self.show_main_menu(person)
        elif person.user_status =="enter_credit_type":
            message_text = message_text.lower().strip()
            if not message_text in [ 'cash', 'goods', 'service', 'loan']:
                response = "❌ Invalid credit type. Please click a valid option (e.g. cash, loan):"
                self.whatsapp.send_message(person.phone_number, response)
                return False
            if message_text in ['1','cash']:
                credit_type = 'cash'
            elif message_text in ['2','goods']:
                credit_type = 'goods'
            elif message_text in ['3','service']:
                credit_type = 'service'
            elif message_text in ['4','loan']:
                credit_type = 'loan'
            # elif message_text in ['5','mukando']:
                # credit_type = 'mukando'
            contract.credit_type = credit_type
            contract.save()
            person.user_status = 'enter_end_date'
            person.save()
            response = "Enter Repayment Date e.g 4 July 2026 or (4/7/2026):"
            self.whatsapp.send_message(person.phone_number, response)
            return True
        
        elif person.user_status == "enter_end_date":
            if not message_text:
                response = (
                    "❌ Invalid repayment date. Please enter a valid date "
                    "(e.g., 4 July 2026 or 4/7/2026):"
                )
                self.whatsapp.send_message(person.phone_number, response)
                return False

            formats = [
                "%d %B %Y",   # 4 July 2026
                "%d %b %Y",   # 4 Jul 2026
                "%d/%m/%Y",   # 4/7/2026
                "%d-%m-%Y",   # 4-7-2026
                "%Y-%m-%d",   # 2026-07-04
            ]

            due_date = None

            for fmt in formats:
                try:
                    due_date = datetime.strptime(message_text.strip(), fmt)
                    break
                except ValueError:
                    continue

            if due_date is None:
                response = (
                    "❌ Invalid repayment date. Please enter a valid date "
                    "(e.g., 4 July 2026 or 4/7/2026):"
                )
                self.whatsapp.send_message(person.phone_number, response)
                return False

            # Make timezone-aware if USE_TZ=True
            
            due_date = datetime.strptime(message_text.strip(), fmt).date()

            contract.due_date = due_date
            contract.save()
            person.user_status = "confirm_credit_details"
            person.save()
            end_date= due_date.strftime("%d %B %Y")
            buttons =[
                {"id": "yes", "title": "Yes"},
                {"id": "no", "title": "No"},
                {"id": "exit", "title": "Exit"},
            ]
            message = f"Confirm credit to {borrower.full_name} ({borrower.national_id}) of {contract.currency}{contract.amount:.2f} for {contract.credit_type} to be repaid on {end_date}"
            self.whatsapp.send_interactive_buttons(person.phone_number, message, buttons)
            return True
        
        elif person.user_status == "confirm_credit_details":
            if message_text.lower() in ["1", "yes", "yep", "sure"]:
                readable_date = contract.due_date.strftime("%d %B %Y")
                otp = self.generate_otp()
                contract.otp_code = otp
                contract.save()
                self.whatsapp.send_message(person.phone_number, f"Credit details confirmed, waiting for {borrower.full_name} to accept, you will be notified when they accept.")
                time.sleep(1)
                message_to_borrower =(
                    f"If you accept receiving credit from {person.full_name} ({person.national_id})"
                    f"of {contract.currency}{contract.amount:.2f} for {contract.credit_type}, to be repaid on {readable_date}, please enter your pin to confirm or"
                )
                borrower.user_mode='accept_credit'
                borrower.set_session_data('pending_contract_to_confirm_id', contract.id)
                borrower.save()
                buttons = [
                    {'id': 'reject', 'title': 'Reject'},
                ]
                self.whatsapp.send_interactive_buttons(borrower.phone_number, message_to_borrower, buttons)
                # self.whatsapp.send_message(borrower.phone_number, message_to_borrower)
                person.user_mode = "welcome"
                person.set_session_data('direct_lending',False)
                person.save()
                return True
            elif message_text.lower() in ["2", "no", "nah", "nope"]:
                contract.status = "cancelled"
                contract.save()
                person.user_mode = "welcome"
                person.save()
                self.show_main_menu(person)
            elif message_text.lower() in ["3", "exit"]:
                return self.show_main_menu(person)
        
        if message_text.lower() in ["yes", "yeah", "yep", "sure"]:
            response = f"Which currency is credit to {subject_name} - {subject_national_id} ?"
            buttons = [
                        {'id': 'usd', 'title': 'USD'},
                        {'id': 'rand', 'title': 'Rand'},
                        {'id': 'zwl', 'title': 'ZWL'}
                    ]
            self.whatsapp.send_interactive_buttons(person.phone_number, response, buttons)
            person.user_mode = 'lend_money'
            person.user_status = 'enter_credit_currency'
            person.save()
        elif message_text.lower() in ["no", "nah", "nope"]:
            self.whatsapp.send_message(person.phone_number, response)
            return self.show_main_menu(person=person, welcome_message="Lending process cancelled. Welcome back to Credi.")
        
        else:
            response = "❌ Invalid response. Please type 'Yes' to proceed or 'No' to cancel."
            self.whatsapp.send_message(person.phone_number, response)
        
        return True
    
    def handle_track_lended(self, person, message_text):
        """Track all lending given by user"""
        loans = LendingContract.objects.filter(lender=person).order_by('-created_at')
        
        if loans.exists():
            response = "📊 *Your Lending History* 📊\n\n"
            total_lent = 0
            total_repaid = 0
            
            for loan in loans:
                status_emoji = "✅" if loan.status == 'settled' else "🔄" if loan.status == 'active' else "⚠️"
                response += f"{status_emoji} *Loan #{loan.id}*\n"
                response += f"   👤 Borrower: {loan.borrower.full_name}\n"
                response += f"   💰 Amount: ${loan.amount:.2f}\n"
                response += f"   📊 Status: {loan.status.upper()}\n"
                if loan.status == 'settled':
                    response += f"   📅 Settled: {loan.settled_at.strftime('%Y-%m-%d')}\n"
                else:
                    response += f"   📅 Due: {loan.due_date.strftime('%Y-%m-%d')}\n"
                response += "\n"
                
                total_lent += loan.amount
                if loan.status == 'settled':
                    total_repaid += loan.amount
            
            response += f"📈 *Summary*\n"
            response += f"   Total Lent: ${total_lent:.2f}\n"
            response += f"   Total Repaid: ${total_repaid:.2f}\n"
            response += f"   Outstanding: ${total_lent - total_repaid:.2f}"
        else:
            response = "📭 You haven't lent any money yet."
        
        return self.whatsapp.send_message(person.phone_number, response)
        return self.show_main_menu(person)
   
    def handle_settle_debt(self, person, message_text):
        """Mark a loan as settled"""
        try:
            loan_id = int(message_text)
            loan = LendingContract.objects.get(id=loan_id, lender=person, status='active')
            loan.settle()
            
            response = "✅ *Loan Settled!* ✅\n\n"
            response += f"Loan #{loan.id} has been marked as settled.\n"
            response += f"💰 Amount: ${loan.amount:.2f} from {loan.borrower.full_name}"
            self.whatsapp.send_message(person.phone_number, response)
            
            # Notify borrower
            borrower_response = "✅ *Loan Settlement Confirmed* ✅\n\n"
            borrower_response += f"Your loan of ${loan.amount:.2f} from {person.full_name} has been marked as settled.\n"
            borrower_response += "Thank you for your timely repayment!"
            
            self.whatsapp.send_message(loan.borrower.phone_number, borrower_response)
            
        except (ValueError, LendingContract.DoesNotExist):
            response = "❌ Invalid Loan ID. Please enter a valid Loan ID from the list:"
            self.whatsapp.send_message(person.phone_number, response)
            return False
        
        return self.show_main_menu(person)

    
    def show_main_menu(
        self,
        person,
        welcome_message="",
        title_one="Check Credit Status",
        title_two="Give Credit",
        title_three="Accounting"
    ):
        """Display main menu options."""

        from decimal import Decimal

        from django.db.models import (
            Sum,
            OuterRef,
            Subquery,
            DecimalField,
            F,
            Value,
        )
        from django.db.models.functions import Coalesce

        # ---------------------------------------------------------
        # VERIFY PERSON
        # ---------------------------------------------------------
        if not person.is_verified:
            self.whatsapp.send_message(
                person.phone_number,
                "Finish signup to use the Credi services or "
                "contact 0715239711 for assistance"
            )
            return False

        # ---------------------------------------------------------
        # CHECK LAST MESSAGE
        # ---------------------------------------------------------
        person_last_message = (
            WhatsAppMessage.objects
            .filter(person=person)
            .order_by('-timestamp')
            .first()
        )

        one_hour_ago = timezone.now() - timedelta(hours=1)

        if (
            person_last_message
            and person_last_message.timestamp <= one_hour_ago
        ):
            self.whatsapp.send_message(
                person.phone_number,
                f"Hi {person.full_name}. Welcome back to Credi. "
                f"Enter your pin to continue."
            )

            person.user_mode = 'login'
            person.save(update_fields=['user_mode'])

            return True

        # ---------------------------------------------------------
        # SET USER MODE
        # ---------------------------------------------------------
        person.user_mode = 'welcome'
        person.user_status = 'welcome'
        person.save(update_fields=['user_mode', 'user_status'])

        user_name = person.full_name or "there"

        if not welcome_message:

            welcome_message = f"*WELCOME {user_name}*\n\n"

            # -----------------------------------------------------
            # CREDIT SCORE / PAYMENT STATUS
            # -----------------------------------------------------
            credit_score = person.credit_score or 0

            person_loans = LendingContract.objects.filter(
                borrower=person,
                status='active'
            )

            if person.oldest_creditor:
                code = "High Risk-Upper"
                payment_status = "🔴"

            elif credit_score >= 800:
                code = "High Risk-Upper"
                payment_status = "🔴"

            elif credit_score >= 600:
                code = "High Risk-Lower"
                payment_status = "🟠"

            elif credit_score >= 300:
                code = "Medium Risk"
                payment_status = "🟡"

            elif not person_loans.exists():
                code = "No Transaction History"
                payment_status = "🔘"

            else:
                code = "Low Risk"
                payment_status = "🟢"

            # -----------------------------------------------------
            # CURRENCY LABELS
            # -----------------------------------------------------
            currency_labels = {
                'usd': 'US$',
                'rand': 'R',
                'zwl': 'ZWL$',
            }

            decimal_field = DecimalField(
                max_digits=12,
                decimal_places=2
            )

            zero_value = Value(
                Decimal('0.00'),
                output_field=decimal_field
            )

            # -----------------------------------------------------
            # CONFIRMED RECEIPTS PER CONTRACT
            #
            # This subquery calculates the total confirmed receipts
            # belonging to each individual lending contract.
            # -----------------------------------------------------
            confirmed_receipts = (
                Receipt.objects
                .filter(
                    lending_contract=OuterRef('pk'),
                    confirmed=True
                )
                .values('lending_contract')
                .annotate(
                    total=Sum('amount')
                )
                .values('total')
            )

            # -----------------------------------------------------
            # CREDIT TAKEN
            #
            # Total credit borrowed, grouped by currency.
            # -----------------------------------------------------
            credit_taken_by_currency = (
                LendingContract.objects
                .filter(
                    borrower=person,
                    status='active'
                )
                .values('currency')
                .annotate(
                    total=Sum('amount')
                )
                .order_by('currency')
            )

            # -----------------------------------------------------
            # CREDIT OWING - OVERDUE
            #
            # Only overdue contracts are included.
            # Outstanding = original amount - confirmed receipts.
            # -----------------------------------------------------
            owing_by_currency = (
                LendingContract.objects
                .filter(
                    borrower=person,
                    status='active',
                    due_date__lt=timezone.now()
                )
                .annotate(
                    total_paid=Coalesce(
                        Subquery(
                            confirmed_receipts,
                            output_field=decimal_field
                        ),
                        zero_value
                    )
                )
                .annotate(
                    outstanding=F('amount') - F('total_paid')
                )
                .filter(
                    outstanding__gt=0
                )
                .values('currency')
                .annotate(
                    total=Sum('outstanding')
                )
                .order_by('currency')
            )

            # -----------------------------------------------------
            # CREDIT GIVEN - DEBTORS
            #
            # FIX:
            # Subtract confirmed receipts from every loan given.
            #
            # This ensures that if you lend someone $10 and they
            # repay $5, your outstanding debtors show $5.
            # -----------------------------------------------------
            credit_given_by_currency = (
                LendingContract.objects
                .filter(
                    lender=person,
                    status='active'
                )
                .annotate(
                    total_paid=Coalesce(
                        Subquery(
                            confirmed_receipts,
                            output_field=decimal_field
                        ),
                        zero_value
                    )
                )
                .annotate(
                    outstanding=F('amount') - F('total_paid')
                )
                .filter(
                    outstanding__gt=0
                )
                .values('currency')
                .annotate(
                    total=Sum('outstanding')
                )
                .order_by('currency')
            )

            # -----------------------------------------------------
            # FORMAT CURRENCY TOTALS
            # -----------------------------------------------------
            def format_currency_totals(currency_totals):

                if not currency_totals:
                    return "-"

                lines = []

                for item in currency_totals:

                    currency = item.get('currency')

                    total = item.get('total') or Decimal('0.00')

                    currency_label = currency_labels.get(
                        currency,
                        str(currency).upper() if currency else ''
                    )

                    lines.append(
                        f"{currency_label}{total:,.2f}"
                    )

                return "\n".join(lines)

            # -----------------------------------------------------
            # FORMAT FINANCIAL VALUES
            # -----------------------------------------------------
            credit_taken_display = format_currency_totals(
                credit_taken_by_currency
            )

            owing_display = format_currency_totals(
                owing_by_currency
            )

            credit_given_display = format_currency_totals(
                credit_given_by_currency
            )

            # -----------------------------------------------------
            # HISTORICAL CREDIT FALLBACK
            # -----------------------------------------------------
            if not credit_taken_by_currency:

                credit_history = person.credit_histories.first()

                if credit_history:

                    historical_total = (
                        credit_history.total_borrowed
                        or Decimal('0.00')
                    )

                    credit_taken_display = (
                        f"{historical_total:,.2f}"
                    )

                if person.oldest_creditor:

                    credit_taken_display = (
                        f"{person.currency} "
                        f"{float(person.amount_owed):,.2f}"
                    )

            # -----------------------------------------------------
            # LEGACY OVERDUE FALLBACK
            # -----------------------------------------------------
            if owing_display == "-" and person.oldest_creditor:

                owing_display = (
                    f"{person.currency} "
                    f"{float(person.amount_owed):,.2f}"
                )

            # -----------------------------------------------------
            # WELCOME MESSAGE
            # -----------------------------------------------------
            welcome_message += (
                "*Your Credit Status*:\n"
                f"{code} {payment_status}\n\n"
                "*NET STATUS*\n"
                "*Credit Owing - Total*\n"
                f"\t{credit_taken_display}\n\n"
                "*Credit Owing - Overdue*\n"
                f"\t{owing_display}\n\n"
                "*Debtors*\n"
                f"\t{credit_given_display}\n\n"
                "Options:\n"
            )

        # ---------------------------------------------------------
        # SEND INTERACTIVE BUTTONS
        # ---------------------------------------------------------
        buttons = [
            {
                'id': 'lend_money',
                'title': title_one
            },
            {
                'id': 'give_credit',
                'title': title_two
            },
            {
                'id': 'accounting',
                'title': title_three
            }
        ]

        self.whatsapp.send_interactive_buttons(
            to_number=person.phone_number,
            text=welcome_message,
            buttons=buttons,
            header_text=None,
            footer_text="type 'help' for usage instructions"
        )

        return True
    
    def format_credit_report(self, person, credit_history, is_self_check=""):
        from urllib.parse import quote
        """Format credit report for display"""
        score = person.credit_score or 0
        if person.oldest_creditor:
            risk = "High Risk-Upper"
            emoji = "🔴"
        elif score >= 800:
            risk = "High Risk-Upper"
            emoji = "🔴"
        elif score >= 600:
            risk="High Risk-Lower"
            emoji="🟠"
        elif score >= 300:
            emoji="🟡"
            risk="Medium Risk"
        else:
            emoji="🟢"
            risk="Low Risk"
        active_credit_histories = person.loans_taken.filter(status='active').count()
        defaulted_loans_taken = person.loans_taken.filter(status='defaulted').count()
        if defaulted_loans_taken <= 0:
            credit_history = person.credit_histories.first()
            if credit_history:
                defaulted_loans_taken = credit_history.total_claims + credit_history.total_courts
        
        report = f"*{is_self_check}credit status Report*\n\n"
        report += f"*{person.national_id} -{person.full_name or 'N/A'}*\n\n"
        report += f"*Listed Address:*\n\t{person.address}\n\n"
        report += f"*Status -* {risk} {emoji}\n"
        report += f"*Active Credit  -* {active_credit_histories}\n"
        report += f"*In Arrears  -* {defaulted_loans_taken}"
        
        if person.oldest_creditor:
            report += f"\n🏦 *Oldest Creditor:* {person.oldest_creditor}\n"
            report += f"💰 *Amount Owed:* {person.currency} {float(person.amount_owed):.2f}\n"
            if is_self_check:
                whatsapp_message = (
                    f"Hi, I'm {person.full_name or 'N/A'}, "
                    f"ID Number: {person.national_id}. "
                    "I have checked my credit status and would like "
                    "assistance with clearing my name. "
                    "Please guide me through the process. Thank you."
                )
                whatsapp_number = "263715239711"

                whatsapp_link = (
                    f"https://wa.me/{whatsapp_number}"
                    f"?text={quote(whatsapp_message)}"
                )
            else:
                whatsapp_link = (
                    f"For assistance with clearing these records, contact us here: +263715239711"
                )


            report += f"\n\n📲 *For clearance assistance click here:*\n{whatsapp_link}"
        
        return report
    
    def initiate_credit_check(self, person, borrower, require_otp=True):
        """Initiate the actual credit check process"""
        # Check if person is checking themselves
        borrower_name = getattr(borrower, 'full_name', '')
        creditor_name = getattr(person, 'full_name', 'A Private Checker')
        if not person or not borrower:
            return self.whatsapp.send_message(person.phone_number, "Error fetching subject details. Please try again later. ICC-001")
        if borrower.phone_number == person.phone_number:
            # Self check - no SMS required
            credit_check = CreditCheck.objects.create(
                checker=person,
                subject=borrower,
                check_type='self_check',
                status='completed'
            )
            
            credit_history = self.get_credit_history(borrower)
            credit_check.credit_history_snapshot = credit_history
            credit_check.checked_at = timezone.now()
            credit_check.save()
            
            response = self.format_credit_report(borrower, credit_history,f"Self ")
            return self.whatsapp.send_message(person.phone_number, response)
            # return self.show_main_menu(person)
        else:
            # Third party check - need OTP
            otp_code = self.generate_otp()
            credit_check = CreditCheck.objects.create(
                checker=person,
                subject=borrower,
                check_type='third_party',
                status='pending_otp',
                otp_code=otp_code,
                expires_at=timezone.now() + timedelta(minutes=10)
            )
            person.set_session_data('current_credit_check_id', credit_check.id)
            
            if require_otp:
            # Send SMS to checker
                message = f"Hi {borrower_name},\n\n{creditor_name} wants to check your credit status, enter your PIN if you agree.\n\n _You can safely ignore this message if you believe this is a mistake._"
                self.whatsapp.send_message(borrower.phone_number, message)
                borrower.user_mode='accept_status_check'
                borrower.set_session_data('pending_credit_check_id', credit_check.id)
                borrower.save()
                # person.user_status = 'otp_confirmation'
                # person.save()
                
                response = f"A credit status check has been requested to {borrower_name}, you will receive an update once they respond."
                return self.whatsapp.send_message(person.phone_number, response)
            
            subject_name = borrower.full_name
            subject_national_id = borrower.national_id
            response = f"Which currency is credit to {subject_name} - {subject_national_id} ?"
            buttons = [
                        {'id': 'usd', 'title': 'USD'},
                        {'id': 'rand', 'title': 'Rand'},
                        {'id': 'zwl', 'title': 'ZWL'}
                    ]
            self.whatsapp.send_interactive_buttons(person.phone_number, response, buttons)
            person.user_mode = 'lend_money'
            person.user_status = 'enter_credit_currency'
            person.set_session_data('lending_borrower_id', credit_check.subject.id)
            person.save()
            return True
    
    
    def get_credit_history(self, person):
        """Get or generate credit history for a person"""
        score = person.credit_score or 0
        try:
            credit = CreditHistory.objects.get(person=person)

            if score >= 800:
                risk = "High Risk-Upper"
            elif score >= 600:
                risk="High Risk-Lower"
            elif score >= 300:
                risk="Medium Risk"
            else:
                risk="Low Risk"
            return {
                'credit_score': person.credit_score,
                'total_borrowed': float(credit.total_borrowed),
                'total_repaid': float(credit.total_repaid),
                'outstanding_balance': float(credit.outstanding_balance),
                'default_risk': risk,
            }
        except CreditHistory.DoesNotExist:
            # Generate credit history based on credit score
   
            if score >= 800:
                risk = "High Risk-Upper"
            elif score >= 600:
                risk="High Risk-Lower"
            elif score >= 300:
                risk="Medium Risk"
            else:
                risk="Low Risk"
            return {
                'credit_score': score,
                'total_borrowed': 0.00,
                'total_repaid': 0.00,
                'outstanding_balance': 0.00,
                'default_risk': risk,
            }