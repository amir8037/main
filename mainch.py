import asyncio
import logging
import random
from contextlib import closing
from datetime import datetime, timedelta

from aiogram import Bot, Dispatcher, types, F
from aiogram.types import (
    InlineKeyboardButton, 
    InlineKeyboardMarkup, 
    LabeledPrice,
    ReplyKeyboardMarkup,
    KeyboardButton,
    PreCheckoutQuery,
    Message,
    SuccessfulPayment,
    CallbackQuery
)
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.filters import Command, StateFilter

from config import BOT_TOKEN, OWNER_ID, DATABASE_PATH, PRIZE_PERCENTAGE
from database import (
    init_database, get_db, save_user, has_accepted_rules, accept_rules,
    get_mandatory_channels, add_mandatory_channel, remove_mandatory_channel,
    get_start_message, set_start_message, check_user_membership
)

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher(storage=MemoryStorage())

# FSM States
class AdminStates(StatesGroup):
    waiting_channel_id = State()
    waiting_challenge_title = State()
    waiting_challenge_desc = State()
    waiting_winners_count = State()
    waiting_end_time = State()
    waiting_custom_time = State()
    waiting_manual_channel_id = State()
    waiting_manual_channel_name = State()
    waiting_start_message = State()  # NEW
    waiting_mandatory_channel = State()  # NEW

def is_owner(uid: int) -> bool:
    """Check if user is the owner/admin"""
    return uid == OWNER_ID

def now_iso():
    """Get current ISO timestamp"""
    return datetime.now().isoformat()

def format_datetime(dt):
    """Format datetime to readable format"""
    return dt.strftime('%Y-%m-%d %H:%M')

def format_time_remaining(end_time_str: str) -> str:
    """Format time remaining until end"""
    try:
        end_time = datetime.fromisoformat(end_time_str)
        now = datetime.now()
        diff = end_time - now
        
        if diff.total_seconds() <= 0:
            return "⏰ Expired"
        
        days = diff.days
        hours, remainder = divmod(diff.seconds, 3600)
        minutes, _ = divmod(remainder, 60)
        
        if days > 0:
            return f"{days}d {hours}h {minutes}m"
        elif hours > 0:
            return f"{hours}h {minutes}m"
        else:
            return f"{minutes}m"
    except:
        return "⏰ Unknown"

def get_active_challenges():
    """Get all active challenges"""
    with get_db() as conn:
        c = conn.cursor()
        return c.execute("""
            SELECT c.*, ch.title as channel_title 
            FROM challenges c 
            JOIN channels ch ON c.channel_id = ch.channel_id 
            WHERE c.status = 'active' AND c.end_time > ?
            ORDER BY c.created_at DESC
        """, (now_iso(),)).fetchall()

def get_challenge_stats(challenge_id: int):
    """Get challenge statistics"""
    with get_db() as conn:
        c = conn.cursor()
        
        # Get total tickets
        total_tickets = c.execute(
            "SELECT COUNT(*) as count FROM tickets WHERE challenge_id = ?", 
            (challenge_id,)
        ).fetchone()['count']
        
        # Get unique participants
        unique_participants = c.execute(
            "SELECT COUNT(DISTINCT user_id) as count FROM tickets WHERE challenge_id = ?", 
            (challenge_id,)
        ).fetchone()['count']
        
        return {
            'total_tickets': total_tickets,
            'unique_participants': unique_participants
        }

def get_main_keyboard(user_id: int) -> ReplyKeyboardMarkup:
    """Get main reply keyboard"""
    if has_accepted_rules(user_id):
        rules_text = "📋 Rules ✅ You have accepted the rules"
    else:
        rules_text = "📋 Rules"
    
    keyboard = ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=rules_text)],
            [KeyboardButton(text="🎯 Active Challenges"), KeyboardButton(text="📊 Ticket History")]
        ],
        resize_keyboard=True,
        one_time_keyboard=False
    )
    return keyboard

async def check_mandatory_channels_membership(user_id: int) -> tuple[bool, list]:
    """Check if user is member of all mandatory channels"""
    mandatory_channels = get_mandatory_channels()
    if not mandatory_channels:
        return True, []
    
    not_joined = []
    for channel in mandatory_channels:
        is_member = await check_user_membership(bot, user_id, channel['channel_id'])
        if not is_member:
            not_joined.append(channel)
    
    return len(not_joined) == 0, not_joined

def select_winners(challenge_id: int):
    """Select random winners for a challenge"""
    with get_db() as conn:
        c = conn.cursor()
        
        # Get challenge info
        challenge = c.execute("SELECT * FROM challenges WHERE id = ?", (challenge_id,)).fetchone()
        if not challenge:
            return []
        
        # Get all tickets
        tickets = c.execute("SELECT user_id FROM tickets WHERE challenge_id = ?", (challenge_id,)).fetchall()
        if not tickets:
            return []
        
        # Create weighted list (each ticket increases chances)
        ticket_pool = [ticket['user_id'] for ticket in tickets]
        
        # Select unique winners
        winners = []
        selected_users = set()
        
        for _ in range(min(challenge['winners_count'], len(set(ticket_pool)))):
            if not ticket_pool:
                break
                
            winner_user_id = random.choice(ticket_pool)
            if winner_user_id not in selected_users:
                selected_users.add(winner_user_id)
                winners.append(winner_user_id)
                
                # Remove all tickets of this user from pool to prevent duplicate wins
                ticket_pool = [uid for uid in ticket_pool if uid != winner_user_id]
        
        # Calculate prizes - EQUAL DISTRIBUTION
        total_tickets = len([ticket['user_id'] for ticket in tickets])
        prize_pool = total_tickets * PRIZE_PERCENTAGE  # 80% of total
        
        # Each winner gets equal share
        prize_per_winner = prize_pool / len(winners) if winners else 0
        
        winner_data = []
        for winner_id in winners:
            # Store winner in database
            c.execute("INSERT INTO winners(challenge_id, user_id, selected_at, prize_amount) VALUES(?, ?, ?, ?)", 
                     (challenge_id, winner_id, now_iso(), prize_per_winner))
            winner_data.append({
                'user_id': winner_id,
                'prize_amount': prize_per_winner
            })
        
        conn.commit()
        return winner_data

def store_purchase(user_id: int, challenge_id: int, amount: int, transaction_hash: str = None):
    """Store purchase record"""
    with get_db() as conn:
        c = conn.cursor()
        c.execute("INSERT INTO user_purchases(user_id, challenge_id, amount, transaction_hash, purchased_at) VALUES(?, ?, ?, ?, ?)", 
                 (user_id, challenge_id, amount, transaction_hash, now_iso()))
        conn.commit()

# --------------- COMMAND HANDLERS ------------------

@dp.message(Command('start'))
async def start_handler(message: Message):
    """Handle /start command"""
    if not message.from_user:
        return
        
    user_id = message.from_user.id
    
    # Save user to database
    save_user(user_id, message.from_user.username or "", message.from_user.first_name or "", message.from_user.last_name or "")
    
    # Check mandatory channels membership
    is_member, not_joined_channels = await check_mandatory_channels_membership(user_id)
    
    if not is_member:
        await show_mandatory_channels(message, not_joined_channels)
        return
    
    # Check if starting with challenge parameter
    if message.text and len(message.text.split()) > 1:
        command_args = message.text.split()
        if command_args[1].startswith('buy_'):
            challenge_id = int(command_args[1].split('_')[1])
            await handle_challenge_purchase(message, challenge_id)
            return
    
    # Show main menu
    await show_main_menu(message)

async def show_mandatory_channels(message: Message, not_joined_channels: list):
    """Show mandatory channels that user needs to join"""
    text = "<b>🔐 To use this bot, you must join the following channels:</b>\n\n"
    
    keyboard_buttons = []
    for channel in not_joined_channels:
        if channel['channel_username']:
            channel_link = f"https://t.me/{channel['channel_username'].replace('@', '')}"
        else:
            channel_link = f"https://t.me/c/{str(channel['channel_id']).replace('-100', '')}"
        
        text += f"📢 {channel['channel_title']}\n"
        keyboard_buttons.append([InlineKeyboardButton(
            text=f"🔗 Join {channel['channel_title']}", 
            url=channel_link
        )])
    
    keyboard_buttons.append([InlineKeyboardButton(text="✅ I joined all channels", callback_data="check_membership")])
    
    keyboard = InlineKeyboardMarkup(inline_keyboard=keyboard_buttons)
    
    await message.answer(text, reply_markup=keyboard)

@dp.callback_query(F.data == "check_membership")
async def check_membership_callback(callback: CallbackQuery):
    """Check if user joined all mandatory channels"""
    if not callback.from_user:
        return
        
    user_id = callback.from_user.id
    
    is_member, not_joined_channels = await check_mandatory_channels_membership(user_id)
    
    if is_member:
        await callback.answer("✅ Access granted!")
        await callback.message.delete()
        await show_main_menu(callback.message)
    else:
        channel_names = [ch['channel_title'] for ch in not_joined_channels]
        await callback.answer(f"❌ You must join: {', '.join(channel_names)}", show_alert=True)

async def show_main_menu(message: Message):
    """Show main menu"""
    if not message.from_user:
        return
        
    user_id = message.from_user.id
    
    # Get custom start message or use default
    custom_message = get_start_message()
    if custom_message:
        text = custom_message
    else:
        text = "<b>🎉 Welcome to Stars Champion Bot!</b>\n\n"
        text += "Participate in exciting challenges and win Telegram ⭐! Buy tickets and join the Challenges."
    
    # Create inline keyboard
    keyboard = InlineKeyboardMarkup(inline_keyboard=[])
    
    # Add admin panel for owner
    if is_owner(user_id):
        keyboard.inline_keyboard.append([InlineKeyboardButton(text="⚙️ Admin Panel", callback_data="admin_panel")])
    
    # Show main keyboard
    main_keyboard = get_main_keyboard(user_id)
    
    await message.answer(text, reply_markup=keyboard if keyboard.inline_keyboard else main_keyboard)

async def show_active_challenges(message: Message):
    """Show all active challenges"""
    challenges = get_active_challenges()
    
    if not challenges:
        await message.answer("❌ No active challenges at the moment")
        return
    
    for challenge in challenges:
        # Build challenge text
        text = f"<b>{challenge['title']}</b>\n\n"
        text += f"{challenge['description']}\n\n"
        
        # Challenge stats
        stats = get_challenge_stats(challenge['id'])
        text += f"<b>Total Tickets: {stats['total_tickets']}</b>\n"
        text += f"<b>Participants: {stats['unique_participants']}</b>\n"
        text += f"<b>Winners: {challenge['winners_count']}</b>\n"
        
        # Time remaining
        time_remaining = format_time_remaining(challenge['end_time'])
        text += f"<b>Time Remaining: {time_remaining}</b>"
        
        # Get bot username for deep link
        bot_info = await bot.get_me()
        bot_username = bot_info.username
        
        # Create inline keyboard
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(text="💰 Pay ⭐", url=f"https://t.me/{bot_username}?start=buy_{challenge['id']}"),
                InlineKeyboardButton(text="Show Stats", callback_data=f"stats:{challenge['id']}")
            ],
            [
                InlineKeyboardButton(text="🎟️ My Tickets", callback_data=f"my_tickets:{challenge['id']}")
            ]
        ])
        
        await message.answer(text, reply_markup=keyboard)

async def handle_challenge_purchase(message: Message, challenge_id: int):
    """Handle challenge purchase from deep link"""
    user_id = message.from_user.id
    
    # Check mandatory channels membership first
    is_member, not_joined_channels = await check_mandatory_channels_membership(user_id)
    if not is_member:
        await show_mandatory_channels(message, not_joined_channels)
        return
    
    # Check if challenge exists and is active
    with get_db() as conn:
        c = conn.cursor()
        challenge = c.execute("SELECT * FROM challenges WHERE id = ? AND status = 'active'", (challenge_id,)).fetchone()
    
    if not challenge:
        await message.answer("❌ Challenge not found or expired")
        return
    
    # Check if challenge has ended
    try:
        end_time = datetime.fromisoformat(challenge['end_time'])
        if datetime.now() > end_time:
            await message.answer("⏰ This challenge has already ended")
            return
    except:
        pass
    
    # Check rules acceptance - only show glass button if user hasn't accepted rules AND hasn't purchased from this challenge
    if not has_accepted_rules(user_id) and not has_purchased_from_challenge(user_id, challenge_id):
        # Show rules glass button for first-time buyers who haven't accepted rules
        text = "<b>📋 Challenge Rules</b>\n\n"
        text += "<b>Important Rules and Guidelines:</b>\n\n"
        text += "1️⃣ Each ticket costs 1 Telegram ⭐\n\n"
        text += "2️⃣ You can buy multiple tickets to increase your chances\n\n"
        text += "3️⃣ 80% of collected ⭐ will be distributed among winners\n\n"
        text += "4️⃣ Winners will be selected randomly when challenge ends\n\n"
        text += "5️⃣ Prizes will be paid within 21 days after challenge ends"
        
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ Accept Rules", callback_data=f'accept_buy:{challenge_id}')]
        ])
        
        await message.answer(text, reply_markup=keyboard)
        return

    # If user hasn't accepted rules but has purchased before, just show rules acceptance required
    if not has_accepted_rules(user_id):
        await message.answer("❌ Please accept the rules first to participate in challenges")
        await show_main_menu(message)
        return
    
    # Show ticket purchase options
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="1 ⭐️", callback_data=f'pay:1:{challenge_id}')],
        [InlineKeyboardButton(text="5 ⭐️", callback_data=f'pay:5:{challenge_id}')],
        [InlineKeyboardButton(text="10 ⭐️", callback_data=f'pay:10:{challenge_id}')],
        [InlineKeyboardButton(text="25 ⭐️", callback_data=f'pay:25:{challenge_id}')],
        [InlineKeyboardButton(text="50 ⭐️", callback_data=f'pay:50:{challenge_id}')],
        [InlineKeyboardButton(text="100 ⭐️", callback_data=f'pay:100:{challenge_id}')]
    ])
    
    text = f"🎟️ Select ticket amount for challenge:\n<b>{challenge['title']}</b>"
    await message.answer(text, reply_markup=keyboard)

def has_purchased_from_challenge(user_id: int, challenge_id: int) -> bool:
    """Check if user has purchased from a specific challenge"""
    with get_db() as conn:
        c = conn.cursor()
        result = c.execute("SELECT 1 FROM user_purchases WHERE user_id=? AND challenge_id=?", 
                          (user_id, challenge_id)).fetchone()
        return result is not None

# Handle reply keyboard buttons
@dp.message(F.text.contains("📋 Rules"))
async def rules_button_handler(message: Message):
    """Handle rules button from reply keyboard"""
    if not message.from_user:
        return
        
    user_id = message.from_user.id
    
    # Show rules
    text = "<b>📋 Challenge Rules</b>\n\n"
    text += "<b>Important Rules and Guidelines:</b>\n\n"
    text += "1️⃣ Each ticket costs 1 Telegram ⭐\n\n"
    text += "2️⃣ You can buy multiple tickets to increase your chances\n\n"
    text += "3️⃣ 80% of collected ⭐ will be distributed among winners\n\n"
    text += "4️⃣ Winners will be selected randomly when challenge ends\n\n"
    text += "5️⃣ Prizes will be paid within 21 days after challenge ends"
    
    if has_accepted_rules(user_id):
        text += "\n\n<b>✅ You have already accepted the rules</b>"
    else:
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ Accept Rules", callback_data='accept_rules')]
        ])
        await message.answer(text, reply_markup=keyboard)
        return
        
    await message.answer(text)

@dp.message(F.text.contains("🎯 Active Challenges"))
async def active_challenges_button_handler(message: Message):
    """Handle active challenges button from reply keyboard"""
    if not message.from_user:
        return
    
    # Check mandatory channels membership
    user_id = message.from_user.id
    is_member, not_joined_channels = await check_mandatory_channels_membership(user_id)
    if not is_member:
        await show_mandatory_channels(message, not_joined_channels)
        return
        
    await show_active_challenges(message)

@dp.message(F.text.contains("📊 Ticket History"))
async def ticket_history_button_handler(message: Message):
    """Handle ticket history button from reply keyboard"""
    if not message.from_user:
        return
        
    user_id = message.from_user.id
    
    # Check mandatory channels membership
    is_member, not_joined_channels = await check_mandatory_channels_membership(user_id)
    if not is_member:
        await show_mandatory_channels(message, not_joined_channels)
        return
    
    with get_db() as conn:
        c = conn.cursor()
        
        # Get user's purchases across all challenges
        purchases = c.execute("""
            SELECT up.amount, up.purchased_at, up.challenge_id, c.title as challenge_title
            FROM user_purchases up
            JOIN challenges c ON up.challenge_id = c.id
            WHERE up.user_id = ?
            ORDER BY up.purchased_at DESC
            LIMIT 20
        """, (user_id,)).fetchall()
        
        # Get user's total tickets across all challenges
        total_tickets = c.execute("""
            SELECT COUNT(*) as count 
            FROM tickets 
            WHERE user_id = ?
        """, (user_id,)).fetchone()['count']
    
    if not purchases:
        await message.answer("📊 <b>Your Ticket History</b>\n\n❌ No ticket purchases found.\n\n💰 Start participating in challenges to see your history here!")
        return
    
    text = f"📊 <b>Your Complete Ticket History</b>\n\n"
    text += f"🎫 Total Tickets Owned: {total_tickets}\n\n"
    text += f"📋 Recent Purchases:\n"
    
    total_spent = 0
    for i, purchase in enumerate(purchases, 1):
        purchase_date = datetime.fromisoformat(purchase['purchased_at'])
        formatted_date = format_datetime(purchase_date)
        text += f"{i}. 🎯 {purchase['challenge_title'][:30]}{'...' if len(purchase['challenge_title']) > 30 else ''}\n"
        text += f"    💳 {purchase['amount']} tickets - {formatted_date}\n\n"
        total_spent += purchase['amount']
    
    text += f"💰 Total Spent: {total_spent} ⭐"
    
    await message.answer(text)

# --------------- CALLBACK HANDLERS ------------------

@dp.callback_query(F.data == "accept_rules")
async def accept_rules_callback(callback: CallbackQuery):
    """Accept rules"""
    if not callback.from_user:
        return
        
    user_id = callback.from_user.id
    
    # Mark rules as accepted
    accept_rules(user_id)
    
    await callback.answer("✅ Rules accepted successfully!")
    
    # Update main keyboard
    main_keyboard = get_main_keyboard(user_id)
    await callback.message.delete()
    await callback.message.answer("Rules accepted! You can now participate in challenges.", reply_markup=main_keyboard)

@dp.callback_query(F.data.startswith("accept_buy:"))
async def accept_rules_buy_callback(callback: CallbackQuery):
    """Accept rules and proceed to buy"""
    if not callback.from_user:
        return
        
    user_id = callback.from_user.id
    challenge_id = int(callback.data.split(":")[1])
    
    # Mark rules as accepted
    accept_rules(user_id)
    
    await callback.answer("✅ Rules accepted!")
    
    # Proceed to purchase options
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="1 ⭐️", callback_data=f'pay:1:{challenge_id}')],
        [InlineKeyboardButton(text="5 ⭐️", callback_data=f'pay:5:{challenge_id}')],
        [InlineKeyboardButton(text="10 ⭐️", callback_data=f'pay:10:{challenge_id}')],
        [InlineKeyboardButton(text="25 ⭐️", callback_data=f'pay:25:{challenge_id}')],
        [InlineKeyboardButton(text="50 ⭐️", callback_data=f'pay:50:{challenge_id}')],
        [InlineKeyboardButton(text="100 ⭐️", callback_data=f'pay:100:{challenge_id}')]
    ])
    
    with get_db() as conn:
        c = conn.cursor()
        challenge = c.execute("SELECT title FROM challenges WHERE id = ?", (challenge_id,)).fetchone()
    
    text = f"🎟️ Select ticket amount for challenge:\n<b>{challenge['title'] if challenge else 'Challenge'}</b>"
    await callback.message.edit_text(text, reply_markup=keyboard)

@dp.callback_query(F.data.startswith("my_tickets:"))
async def show_my_tickets_callback(callback: CallbackQuery):
    """Show user's tickets for specific challenge as popup"""
    if not callback.from_user:
        return
        
    user_id = callback.from_user.id
    challenge_id = int(callback.data.split(":")[1])
    
    with get_db() as conn:
        c = conn.cursor()
        
        # Get challenge info
        challenge = c.execute("SELECT * FROM challenges WHERE id = ?", (challenge_id,)).fetchone()
        if not challenge:
            await callback.answer("❌ Challenge not found", show_alert=True)
            return
        
        # Get user's total tickets for this challenge
        total_tickets = c.execute("""
            SELECT COUNT(*) as count 
            FROM tickets 
            WHERE user_id = ? AND challenge_id = ?
        """, (user_id, challenge_id)).fetchone()['count']

    # Beautiful popup with emojis
    text = f"🎟️✨ MY TICKETS ✨🎟️\n\n"
    text += f"🎯 Challenge: {challenge['title']}\n"
    text += f"🎫 Your tickets: {total_tickets}\n\n"
    
    if total_tickets > 0:
        text += f"✅ You're participating in this challenge!\n"
        text += f"🍀 Good luck in the drawing!"
    else:
        text += "❌ No tickets purchased yet.\n"
        text += "💰 Click Pay ⭐ to buy tickets!"
    
    await callback.answer(text, show_alert=True)

@dp.callback_query(F.data.startswith("pay:"))
async def handle_payment(callback: CallbackQuery):
    """Handle payment callback"""
    try:
        parts = callback.data.split(":")
        amount = int(parts[1])
        challenge_id = int(parts[2])
        user_id = callback.from_user.id
        
        # Check if challenge is still active
        with get_db() as conn:
            c = conn.cursor()
            challenge = c.execute("SELECT * FROM challenges WHERE id = ?", (challenge_id,)).fetchone()
        
        if not challenge or challenge['status'] != 'active':
            await callback.answer("❌ Challenge not found or expired", show_alert=True)
            return
        
        # Create invoice
        prices = [LabeledPrice(label=f"{amount} ⭐", amount=amount)]
        
        await bot.send_invoice(
            chat_id=user_id,
            title=f"🎟️ Buy {amount} Tickets",
            description=f"Buy {amount} tickets for challenge: {challenge['title']}",
            payload=f"challenge_{challenge_id}_{amount}",
            provider_token="",
            currency="XTR",
            prices=prices
        )

        await callback.answer("💳 Payment invoice sent.")
        
    except Exception as e:
        logger.error(f"Payment error: {e}")
        await callback.answer("❌ Error creating invoice.", show_alert=True)

@dp.pre_checkout_query()
async def pre_checkout_handler(pre_checkout_query: PreCheckoutQuery):
    """Handle pre-checkout query"""
    await bot.answer_pre_checkout_query(pre_checkout_query.id, ok=True)

@dp.message(F.successful_payment)
async def successful_payment_handler(message: Message):
    """Handle successful payment"""
    if not message.from_user or not message.successful_payment:
        return
        
    user_id = message.from_user.id
    payment = message.successful_payment
    
    try:
        # Parse payload
        payload_parts = payment.invoice_payload.split("_")
        challenge_id = int(payload_parts[1])
        amount = int(payload_parts[2])
        
        # Generate transaction hash (Telegram ⭐ payment ID)
        transaction_hash = payment.telegram_payment_charge_id or "N/A"
        
        # Add tickets to database
        with get_db() as conn:
            c = conn.cursor()
            for _ in range(amount):
                c.execute("INSERT INTO tickets(challenge_id, user_id, bought_at) VALUES(?, ?, ?)", 
                         (challenge_id, user_id, now_iso()))
            conn.commit()
        
        # Store purchase record
        store_purchase(user_id, challenge_id, amount, transaction_hash)
        
        # Send success message with receipt button
        text = f"✅ Payment Successful! {amount} tickets added successfully!"
        # Shorten callback data by using receipt ID instead of full hash
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📄 Receipt", callback_data=f"receipt:{challenge_id}:{amount}")],
            [InlineKeyboardButton(text="🎟️ My Tickets", callback_data=f"my_tickets:{challenge_id}")]
        ])
        
        await message.answer(text, reply_markup=keyboard)
        
    except Exception as e:
        logger.error(f"Error processing payment: {e}")
        await message.answer("Payment failed. Please try again.")

# Receipt state management
receipt_messages = {}

@dp.callback_query(F.data.startswith("receipt:"))
async def show_receipt_callback(callback: CallbackQuery):
    """Show payment receipt with full details and back button"""
    if not callback.from_user:
        return
        
    user_id = callback.from_user.id
    
    try:
        parts = callback.data.split(":")
        challenge_id = int(parts[1])
        amount = int(parts[2])
        
        with get_db() as conn:
            c = conn.cursor()
            challenge = c.execute("SELECT * FROM challenges WHERE id = ?", (challenge_id,)).fetchone()
            purchase = c.execute("""
                SELECT * FROM user_purchases 
                WHERE user_id = ? AND challenge_id = ? 
                ORDER BY purchased_at DESC LIMIT 1
            """, (user_id, challenge_id)).fetchone()
        
        if not purchase or not challenge:
            await callback.answer("❌ Receipt not found", show_alert=True)
            return
        
        purchase_date = datetime.fromisoformat(purchase['purchased_at'])
        formatted_date = format_datetime(purchase_date)
        transaction_hash = purchase['transaction_hash'] or "N/A"
        
        text = f"🧾 RECEIPT\n\n"
        text += f"🎯 Challenge: {challenge['title']}\n"
        text += f"🎟️ Tickets: {amount}\n"
        text += f"💰 Amount Paid: {amount} ⭐\n"
        text += f"📅 Date: {formatted_date}\n"
        text += f"🔐 Transaction Hash: {transaction_hash}\n"
        text += f"🆔 Challenge ID: {challenge_id}\n"
        text += f"✅ Status: Confirmed\n"
        text += f"💳 Payment Method: Telegram ⭐"
        
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🔙 Back", callback_data=f"back_receipt:{challenge_id}:{amount}")]
        ])
        
        # Store original message for back button
        receipt_messages[user_id] = {
            'challenge_id': challenge_id,
            'amount': amount,
            'original_text': f"✅ Payment Successful! {amount} tickets added successfully!",
            'original_keyboard': InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="📄 Receipt", callback_data=f"receipt:{challenge_id}:{amount}")],
                [InlineKeyboardButton(text="🎟️ My Tickets", callback_data=f"my_tickets:{challenge_id}")]
            ])
        }
        
        await callback.message.edit_text(text, reply_markup=keyboard)
        
    except Exception as e:
        logger.error(f"Receipt error: {e}")
        await callback.answer("❌ Receipt not found", show_alert=True)

@dp.callback_query(F.data.startswith("back_receipt:"))
async def back_from_receipt_callback(callback: CallbackQuery):
    """Go back from receipt to original message"""
    if not callback.from_user:
        return
        
    user_id = callback.from_user.id
    
    if user_id in receipt_messages:
        original_data = receipt_messages[user_id]
        await callback.message.edit_text(
            original_data['original_text'], 
            reply_markup=original_data['original_keyboard']
        )
        del receipt_messages[user_id]
    else:
        await callback.answer("❌ Cannot go back", show_alert=True)

@dp.callback_query(F.data.startswith("stats:"))
async def show_challenge_stats_callback(callback: CallbackQuery):
    """Show challenge statistics as popup"""
    try:
        challenge_id = int(callback.data.split(":")[1])
        
        with get_db() as conn:
            c = conn.cursor()
            
            # Get challenge info
            challenge = c.execute("SELECT * FROM challenges WHERE id = ?", (challenge_id,)).fetchone()
            if not challenge:
                await callback.answer("❌ Challenge not found", show_alert=True)
                return

            # Get stats
            total_tickets = c.execute("SELECT COUNT(*) as count FROM tickets WHERE challenge_id = ?", (challenge_id,)).fetchone()['count']
            unique_participants = c.execute("SELECT COUNT(DISTINCT user_id) as count FROM tickets WHERE challenge_id = ?", (challenge_id,)).fetchone()['count']
            
            # Get winners if challenge is completed
            winners_text = ""
            if challenge['status'] == 'completed':
                winners = c.execute("""
                    SELECT w.prize_amount, w.user_id 
                    FROM winners w 
                    WHERE w.challenge_id = ?
                """, (challenge_id,)).fetchall()
                
                if winners:
                    winners_text = f"\n\n🏆 Winners:\n"
                    for winner in winners:
                        # Get winner's username or name - no numeric ID
                        winner_info = c.execute("SELECT username, first_name FROM users WHERE user_id = ?", (winner['user_id'],)).fetchone()
                        if winner_info and winner_info['username']:
                            winner_display = f"@{winner_info['username']}"
                        elif winner_info and winner_info['first_name']:
                            winner_display = winner_info['first_name']
                        else:
                            winner_display = "Anonymous User"
                        
                        winners_text += f"• {winner_display} - {winner['prize_amount']:.1f} ⭐\n"
            
            prize_pool = int(total_tickets * PRIZE_PERCENTAGE)
            
            stats_text = f"📊 Challenge Stats: {challenge['title']}\n\n"
            stats_text += f"👥 Participants: {unique_participants}\n"
            stats_text += f"🎟️ Total Tickets: {total_tickets}\n"
            stats_text += f"🏆 Winners: {challenge['winners_count']}\n"
            stats_text += f"💰 Prize Pool: {prize_pool} ⭐\n"
            stats_text += f"📅 Status: {'Active' if challenge['status'] == 'active' else 'Completed'}{winners_text}"
            
            await callback.answer(stats_text, show_alert=True)
            
    except Exception as e:
        logger.error(f"Stats popup error: {e}")
        await callback.answer("❌ Error showing stats.", show_alert=True)

# --------------- ADMIN HANDLERS ------------------

@dp.callback_query(F.data == "admin_panel")
async def admin_panel_callback(callback: CallbackQuery):
    """Show admin panel"""
    if not callback.from_user:
        return

    user_id = callback.from_user.id
    
    if not is_owner(user_id):
        await callback.answer("❌ Access denied", show_alert=True)
        return
    
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📝 Edit Start Message", callback_data='edit_start_message')],
        [InlineKeyboardButton(text="📢 Manage Mandatory Channels", callback_data='manage_mandatory_channels')],
        [InlineKeyboardButton(text="➕ Create Challenge", callback_data='create_challenge')],
        [InlineKeyboardButton(text="📋 View Challenges", callback_data='view_challenges')],
        [InlineKeyboardButton(text="📊 View Stats", callback_data='view_stats')],
        [InlineKeyboardButton(text="📢 Register Channel", callback_data='register_channel')],
        [InlineKeyboardButton(text="👥 Participants & Winners", callback_data='view_participants')]
    ])
    
    await callback.message.edit_text("⚙️ Admin Panel", reply_markup=keyboard)

@dp.callback_query(F.data == "edit_start_message")
async def edit_start_message_callback(callback: CallbackQuery, state: FSMContext):
    """Edit start message"""
    if not callback.from_user:
        return
        
    user_id = callback.from_user.id
    
    if not is_owner(user_id):
        await callback.answer("❌ Access denied")
        return
    
    current_message = get_start_message()
    if current_message:
        text = f"Current start message:\n\n{current_message}\n\n"
    else:
        text = "No custom start message set (using default).\n\n"
    
    text += "Send the new start message text:"
    
    await state.set_state(AdminStates.waiting_start_message)
    await callback.message.edit_text(text)

@dp.message(StateFilter(AdminStates.waiting_start_message))
async def get_start_message_text(message: Message, state: FSMContext):
    """Get new start message text"""
    if not message.text:
        await message.answer("❌ Please provide message text.")
        return
    
    set_start_message(message.text)
    await state.clear()
    await message.answer("✅ Start message updated successfully!")

@dp.callback_query(F.data == "manage_mandatory_channels")
async def manage_mandatory_channels_callback(callback: CallbackQuery):
    """Manage mandatory channels"""
    if not callback.from_user:
        return
        
    user_id = callback.from_user.id
    
    if not is_owner(user_id):
        await callback.answer("❌ Access denied")
        return
    
    mandatory_channels = get_mandatory_channels()
    
    text = "<b>📢 Mandatory Channels Management</b>\n\n"
    
    if mandatory_channels:
        text += "Current mandatory channels:\n"
        for channel in mandatory_channels:
            text += f"• {channel['channel_title']} (ID: {channel['channel_id']})\n"
    else:
        text += "No mandatory channels set.\n"
    
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Add Channel", callback_data='add_mandatory_channel')],
        [InlineKeyboardButton(text="➖ Remove Channel", callback_data='remove_mandatory_channel')],
        [InlineKeyboardButton(text="🔙 Back", callback_data='admin_panel')]
    ])
    
    await callback.message.edit_text(text, reply_markup=keyboard)

@dp.callback_query(F.data == "add_mandatory_channel")
async def add_mandatory_channel_callback(callback: CallbackQuery, state: FSMContext):
    """Add mandatory channel"""
    if not callback.from_user:
        return
        
    user_id = callback.from_user.id
    
    if not is_owner(user_id):
        await callback.answer("❌ Access denied")
        return
    
    await state.set_state(AdminStates.waiting_mandatory_channel)
    await callback.message.edit_text("Enter channel ID or username (e.g., @channelname or -100xxxxxxxxx):")

@dp.message(StateFilter(AdminStates.waiting_mandatory_channel))
async def get_mandatory_channel(message: Message, state: FSMContext):
    """Get mandatory channel details"""
    if not message.text:
        await message.answer("❌ Please provide a valid channel ID.")
        return
        
    channel_input = message.text.strip()
    
    try:
        chat = await bot.get_chat(channel_input)
        
        # Add to mandatory channels
        add_mandatory_channel(chat.id, chat.title, chat.username)
        
        await state.clear()
        await message.answer(f"✅ Channel '{chat.title}' added to mandatory channels!")
        
    except Exception as e:
        logger.error(f"Error adding mandatory channel: {e}")
        await message.answer("❌ Could not access channel. Make sure the bot is admin in the channel or the channel exists.")

@dp.callback_query(F.data == "remove_mandatory_channel")
async def remove_mandatory_channel_callback(callback: CallbackQuery):
    """Remove mandatory channel"""
    if not callback.from_user:
        return
        
    user_id = callback.from_user.id
    
    if not is_owner(user_id):
        await callback.answer("❌ Access denied")
        return
    
    mandatory_channels = get_mandatory_channels()
    
    if not mandatory_channels:
        await callback.answer("No mandatory channels to remove", show_alert=True)
        return
    
    keyboard_buttons = []
    for channel in mandatory_channels:
        keyboard_buttons.append([InlineKeyboardButton(
            text=f"🗑️ {channel['channel_title']}", 
            callback_data=f"confirm_remove:{channel['channel_id']}"
        )])
    
    keyboard_buttons.append([InlineKeyboardButton(text="🔙 Back", callback_data='manage_mandatory_channels')])
    
    keyboard = InlineKeyboardMarkup(inline_keyboard=keyboard_buttons)
    
    await callback.message.edit_text("Select channel to remove:", reply_markup=keyboard)

@dp.callback_query(F.data.startswith("confirm_remove:"))
async def confirm_remove_channel(callback: CallbackQuery):
    """Confirm channel removal"""
    if not callback.from_user:
        return
        
    user_id = callback.from_user.id
    
    if not is_owner(user_id):
        await callback.answer("❌ Access denied")
        return
    
    channel_id = int(callback.data.split(":")[1])
    
    # Get channel info before removing
    with get_db() as conn:
        c = conn.cursor()
        channel = c.execute("SELECT * FROM mandatory_channels WHERE channel_id = ?", (channel_id,)).fetchone()
    
    if channel:
        remove_mandatory_channel(channel_id)
        await callback.answer(f"✅ Channel '{channel['channel_title']}' removed from mandatory channels!")
        await manage_mandatory_channels_callback(callback)
    else:
        await callback.answer("❌ Channel not found", show_alert=True)

@dp.callback_query(F.data == "view_participants")
async def view_participants_callback(callback: CallbackQuery):
    """Show participants and winners for admin"""
    if not callback.from_user:
        return
        
    user_id = callback.from_user.id
    
    if not is_owner(user_id):
        await callback.answer("❌ Access denied", show_alert=True)
        return
    
    with get_db() as conn:
        c = conn.cursor()
        challenges = c.execute("SELECT * FROM challenges ORDER BY created_at DESC").fetchall()
    
    if not challenges:
        await callback.answer("No challenges found", show_alert=True)
        return
    
    text = "<b>📋 Challenges - Participants & Winners</b>\n\n"
    
    for challenge in challenges:
        with get_db() as conn:
            c = conn.cursor()
            
            # Get participants
            participants = c.execute("""
                SELECT DISTINCT u.user_id, u.username, COUNT(t.id) as ticket_count
                FROM tickets t
                JOIN users u ON t.user_id = u.user_id
                WHERE t.challenge_id = ?
                GROUP BY u.user_id, u.username
                ORDER BY ticket_count DESC
            """, (challenge['id'],)).fetchall()
            
            # Get winners
            winners = c.execute("""
                SELECT w.user_id, w.prize_amount
                FROM winners w
                WHERE w.challenge_id = ?
                ORDER BY w.prize_amount DESC
            """, (challenge['id'],)).fetchall()
        
        text += f"🎯 <b>{challenge['title']}</b>\n"
        text += f"📅 {format_datetime(datetime.fromisoformat(challenge['created_at']))}\n\n"
        
        if participants:
            text += f"👥 <b>Participants ({len(participants)}):</b>\n"
            for p in participants[:5]:  # Show top 5
                username = f"@{p['username']}" if p['username'] else "Anonymous User"
                text += f"• {username} - {p['ticket_count']} tickets\n"
            if len(participants) > 5:
                text += f"... and {len(participants) - 5} more\n"
        
        if winners:
            text += f"\n🏆 <b>Winners:</b>\n"
            for w in winners:
                # Get winner's username or name
                with get_db() as winner_conn:
                    w_cursor = winner_conn.cursor()
                    winner_info = w_cursor.execute("SELECT username, first_name FROM users WHERE user_id = ?", (w['user_id'],)).fetchone()
                if winner_info and winner_info['username']:
                    winner_display = f"@{winner_info['username']}"
                elif winner_info and winner_info['first_name']:
                    winner_display = winner_info['first_name']
                else:
                    winner_display = "Anonymous User"
                
                text += f"• {winner_display} - {w['prize_amount']:.1f} ⭐\n"
        else:
            text += f"\n🏆 <b>Winners:</b> Not selected yet\n"
        
        text += "─" * 30 + "\n\n"
    
    # Truncate if too long
    if len(text) > 3500:
        text = text[:3500] + "...\n\n<i>List truncated. Use /admin for more options.</i>"
    
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔙 Back", callback_data='admin_panel')]
    ])
    
    await callback.message.edit_text(text, reply_markup=keyboard)

@dp.callback_query(F.data == "register_channel")
async def register_channel_start(callback: CallbackQuery, state: FSMContext):
    """Start channel registration"""
    if not callback.from_user:
        return
        
    user_id = callback.from_user.id
    
    if not is_owner(user_id):
        await callback.answer("❌ Access denied")
        return
    
    await state.set_state(AdminStates.waiting_manual_channel_id)
    await callback.message.edit_text("Please enter the channel ID (e.g., @channelname or -100xxxxxxxxx):")

@dp.message(StateFilter(AdminStates.waiting_manual_channel_id))
async def get_channel_id(message: Message, state: FSMContext):
    """Get channel ID for registration"""
    if not message.text:
        await message.answer("❌ Please provide a valid channel ID.")
        return
        
    channel_id = message.text.strip()
    
    # Try to get channel info
    try:
        chat = await bot.get_chat(channel_id)
        
        # Store in database
        with get_db() as conn:
            c = conn.cursor()
            c.execute("INSERT OR REPLACE INTO channels (channel_id, title) VALUES (?, ?)",
                     (chat.id, chat.title))
            conn.commit()
        
        await state.clear()
        await message.answer(f"✅ Channel '{chat.title}' registered successfully!")
        
    except Exception as e:
        logger.error(f"Error registering channel: {e}")
        await message.answer("❌ Could not access channel. Make sure the bot is admin in the channel.")

@dp.callback_query(F.data == "create_challenge")
async def create_challenge_start(callback: CallbackQuery, state: FSMContext):
    """Start challenge creation"""
    if not callback.from_user:
        return
        
    user_id = callback.from_user.id
    
    if not is_owner(user_id):
        await callback.answer("❌ Access denied")
        return
    
    await state.set_state(AdminStates.waiting_challenge_title)
    await callback.message.edit_text("Enter challenge title:")

@dp.message(StateFilter(AdminStates.waiting_challenge_title))
async def get_challenge_title(message: Message, state: FSMContext):
    """Get challenge title"""
    if not message.text:
        await message.answer("❌ Please provide a title.")
        return
        
    await state.update_data(title=message.text.strip())
    await state.set_state(AdminStates.waiting_challenge_desc)
    await message.answer("Enter challenge description:")

@dp.message(StateFilter(AdminStates.waiting_challenge_desc))
async def get_challenge_description(message: Message, state: FSMContext):
    """Get challenge description"""
    if not message.text:
        await message.answer("❌ Please provide a description.")
        return
        
    await state.update_data(description=message.text.strip())
    await state.set_state(AdminStates.waiting_winners_count)
    await message.answer("Enter number of winners:")

@dp.message(StateFilter(AdminStates.waiting_winners_count))
async def get_winners_count(message: Message, state: FSMContext):
    """Get winners count"""
    if not message.text:
        await message.answer("❌ Please provide a number.")
        return
        
    try:
        winners_count = int(message.text.strip())
        if winners_count < 1:
            raise ValueError("Must be at least 1")

        await state.update_data(winners_count=winners_count)
        await state.set_state(AdminStates.waiting_end_time)
        
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="5 min", callback_data='time:5m'), InlineKeyboardButton(text="10 min", callback_data='time:10m')],
            [InlineKeyboardButton(text="15 min", callback_data='time:15m'), InlineKeyboardButton(text="30 min", callback_data='time:30m')],
            [InlineKeyboardButton(text="1 Hour", callback_data='time:1h'), InlineKeyboardButton(text="2 Hours", callback_data='time:2h')],
            [InlineKeyboardButton(text="6 Hours", callback_data='time:6h'), InlineKeyboardButton(text="12 Hours", callback_data='time:12h')],
            [InlineKeyboardButton(text="1 Day", callback_data='time:1d'), InlineKeyboardButton(text="3 Days", callback_data='time:3d')],
            [InlineKeyboardButton(text="1 Week", callback_data='time:1w')],
            [InlineKeyboardButton(text="⏰ Custom Time", callback_data='time:custom')]
        ])

        await message.answer("Select challenge duration:", reply_markup=keyboard)
        
    except ValueError:
        await message.answer("❌ Please enter a valid number greater than 0")

@dp.callback_query(F.data.startswith('time:'))
async def select_end_time(callback: CallbackQuery, state: FSMContext):
    """Select challenge end time"""
    if not callback.from_user:
        return
        
    time_option = callback.data.split(':')[1]
    
    if time_option == 'custom':
        await state.set_state(AdminStates.waiting_custom_time)
        await callback.message.edit_text("Enter end time in format: YYYY-MM-DD HH:MM\nExample: 2024-12-25 15:30")
        return
    
    # Calculate end time
    now = datetime.now()
    
    if time_option == '5m':
        end_time = now + timedelta(minutes=5)
    elif time_option == '10m':
        end_time = now + timedelta(minutes=10)
    elif time_option == '15m':
        end_time = now + timedelta(minutes=15)
    elif time_option == '30m':
        end_time = now + timedelta(minutes=30)
    elif time_option == '1h':
        end_time = now + timedelta(hours=1)
    elif time_option == '2h':
        end_time = now + timedelta(hours=2)
    elif time_option == '6h':
        end_time = now + timedelta(hours=6)
    elif time_option == '12h':
        end_time = now + timedelta(hours=12)
    elif time_option == '1d':
        end_time = now + timedelta(days=1)
    elif time_option == '3d':
        end_time = now + timedelta(days=3)
    elif time_option == '1w':
        end_time = now + timedelta(weeks=1)
    else:
        await callback.answer("❌ Invalid time option")
        return
    
    await state.update_data(end_time=end_time.isoformat())
    await create_challenge_final(callback, state)

@dp.message(StateFilter(AdminStates.waiting_custom_time))
async def get_custom_time(message: Message, state: FSMContext):
    """Get custom end time"""
    if not message.text:
        await message.answer("❌ Please provide a time.")
        return
        
    try:
        time_str = message.text.strip()
        end_time = datetime.strptime(time_str, '%Y-%m-%d %H:%M')
        
        if end_time <= datetime.now():
            await message.answer("❌ Time must be in the future")
            return
        
        await state.update_data(end_time=end_time.isoformat())
        await create_challenge_final(message, state)
        
    except ValueError:
        await message.answer("❌ Invalid time format. Please use: YYYY-MM-DD HH:MM")

async def create_challenge_final(message_or_callback, state: FSMContext):
    """Create the challenge"""
    if not hasattr(message_or_callback, 'from_user') or not message_or_callback.from_user:
        return
        
    data = await state.get_data()
    
    # Get first registered channel
    with get_db() as conn:
        c = conn.cursor()
        channel = c.execute("SELECT * FROM channels ORDER BY channel_id LIMIT 1").fetchone()
    
    if not channel:
        success_message = "❌ No channel registered. Please register a channel first."
    else:
        # Create challenge in database
        end_time = datetime.fromisoformat(data['end_time'])
        
        with get_db() as conn:
            c = conn.cursor()
            c.execute("""INSERT INTO challenges(channel_id, title, description, winners_count, end_time, created_at) 
                         VALUES(?, ?, ?, ?, ?, ?)""", (
                channel['channel_id'],
                data['title'],
                data['description'],
                data['winners_count'],
                data['end_time'],
                now_iso()
            ))
            challenge_id = c.lastrowid
            conn.commit()
        
        # Create challenge post for the channel
        try:
            # Create the challenge post text
            post_text = f"<b>{data['title']}</b>\n\n"
            post_text += f"{data['description']}\n\n"
            post_text += f"🏆 Winners: {data['winners_count']} people\n"
            post_text += f"⏰ Ends: {format_datetime(end_time)}\n\n"
            post_text += "💡 1 ⭐ = 1 ticket\n"
            post_text += "🎁 80% of ⭐ will be distributed among winners\n\n"
            post_text += "To participate in the challenge, click the buttons below:"
            
            # Get bot info to get username
            bot_info = await bot.get_me()
            bot_username = bot_info.username
            
            # Create inline keyboard for the post - REMOVED TICKET HISTORY BUTTON
            keyboard = InlineKeyboardMarkup(inline_keyboard=[
                [
                    InlineKeyboardButton(text="💰 Pay ⭐", url=f"https://t.me/{bot_username}?start=buy_{challenge_id}"),
                    InlineKeyboardButton(text="📊 Show Stats", callback_data=f"stats:{challenge_id}")
                ],
                [InlineKeyboardButton(text="🎟️ My Tickets", callback_data=f"my_tickets:{challenge_id}")]
            ])
            
            # Send the post to the channel
            post_message = await bot.send_message(
                chat_id=channel['channel_id'],
                text=post_text,
                reply_markup=keyboard
            )
            
            # Update challenge with post message ID
            with get_db() as conn:
                c = conn.cursor()
                c.execute("UPDATE challenges SET post_message_id = ? WHERE id = ?", 
                         (post_message.message_id, challenge_id))
                conn.commit()
            
            success_message = f"✅ Challenge successfully created and posted in channel {channel['title']}!"
        except Exception as e:
            logger.error(f"Error posting challenge to channel: {e}")
            success_message = f"✅ Challenge created but error posting to channel: {str(e)}"
    
    await state.clear()
    
    if hasattr(message_or_callback, 'message') and message_or_callback.message:
        await message_or_callback.message.edit_text(success_message)
    else:
        await message_or_callback.answer(success_message)

@dp.callback_query(F.data == "view_challenges")
async def view_challenges(callback: CallbackQuery):
    """View all challenges"""
    if not callback.from_user:
        return
        
    user_id = callback.from_user.id
    
    if not is_owner(user_id):
        await callback.answer("❌ Access denied")
        return
    
    with get_db() as conn:
        c = conn.cursor()
        challenges = c.execute("""
            SELECT c.*, ch.title as channel_title 
            FROM challenges c 
            JOIN channels ch ON c.channel_id = ch.channel_id 
            ORDER BY c.created_at DESC
            LIMIT 10
        """).fetchall()
    
    if not challenges:
        await callback.message.edit_text("❌ No challenges found")
        return
    
    text = "📋 <b>Recent Challenges:</b>\n\n"
    for challenge in challenges:
        stats = get_challenge_stats(challenge['id'])
        status_emoji = "🟢" if challenge['status'] == 'active' else "🔴"
        
        text += f"{status_emoji} <b>{challenge['title']}</b>\n"
        text += f"📢 {challenge['channel_title']}\n"
        text += f"🎟️ Tickets: {stats['total_tickets']} | 👥 Participants: {stats['unique_participants']}\n"
        text += f"🏆 Winners: {challenge['winners_count']}\n"
        text += f"📅 Created: {format_datetime(datetime.fromisoformat(challenge['created_at']))}\n\n"

    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔙 Back", callback_data='admin_panel')]
    ])

    await callback.message.edit_text(text, reply_markup=keyboard)

@dp.callback_query(F.data == "view_stats")
async def view_stats(callback: CallbackQuery):
    """View bot statistics"""
    if not callback.from_user:
        return
        
    user_id = callback.from_user.id
    
    if not is_owner(user_id):
        await callback.answer("❌ Access denied")
        return
    
    with get_db() as conn:
        c = conn.cursor()
        
        # Get total users
        total_users = c.execute("SELECT COUNT(*) as count FROM users").fetchone()['count']
        
        # Get total challenges
        total_challenges = c.execute("SELECT COUNT(*) as count FROM challenges").fetchone()['count']
        
        # Get active challenges
        active_challenges = c.execute("SELECT COUNT(*) as count FROM challenges WHERE status = 'active'").fetchone()['count']
        
        # Get total tickets sold
        total_tickets = c.execute("SELECT COUNT(*) as count FROM tickets").fetchone()['count']
        
        # Get total revenue (stars collected)
        total_revenue = total_tickets  # 1 ticket = 1 star
        
        # Get users who accepted rules
        rules_accepted = c.execute("SELECT COUNT(*) as count FROM rules_accepted").fetchone()['count']
    
    text = f"📊 <b>Bot Statistics:</b>\n\n"
    text += f"👥 Total Users: {total_users}\n"
    text += f"✅ Rules Accepted: {rules_accepted}\n"
    text += f"🎯 Total Challenges: {total_challenges}\n"
    text += f"🟢 Active Challenges: {active_challenges}\n"
    text += f"🎟️ Total Tickets Sold: {total_tickets}\n"
    text += f"⭐ Total ⭐ Collected: {total_revenue}\n"
    text += f"💰 Revenue (80% to winners): {int(total_revenue * PRIZE_PERCENTAGE)}\n"
    text += f"🔧 Development Fund (20%): {int(total_revenue * (1 - PRIZE_PERCENTAGE))}"
    
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔙 Back", callback_data='admin_panel')]
    ])
    
    await callback.message.edit_text(text, reply_markup=keyboard)

# --------------- BACKGROUND TASKS ------------------

async def check_expired_challenges():
    """Check for expired challenges and conduct drawing"""
    while True:
        try:
            with get_db() as conn:
                c = conn.cursor()
                expired_challenges = c.execute("""
                    SELECT * FROM challenges 
                    WHERE status = 'active' AND end_time <= ?
                """, (now_iso(),)).fetchall()
                
                for challenge in expired_challenges:
                    logger.info(f"Processing expired challenge: {challenge['id']}")
                    await conduct_challenge_drawing(challenge['id'])
                    
            await asyncio.sleep(60)  # Check every minute
            
        except Exception as e:
            logger.error(f"Error checking expired challenges: {e}")
            await asyncio.sleep(60)

async def conduct_challenge_drawing(challenge_id: int):
    """Conduct drawing for expired challenge and post results"""
    try:
        with get_db() as conn:
            c = conn.cursor()
            
            # Get challenge info
            challenge = c.execute("SELECT * FROM challenges WHERE id = ?", (challenge_id,)).fetchone()
            if not challenge or challenge['status'] != 'active':
                return
            
            # Get all tickets
            tickets = c.execute("SELECT user_id FROM tickets WHERE challenge_id = ?", (challenge_id,)).fetchall()
            if not tickets:
                logger.warning(f"No tickets for challenge {challenge_id}")
                # Mark as completed anyway
                c.execute("UPDATE challenges SET status = 'completed' WHERE id = ?", (challenge_id,))
                conn.commit()
                return
            
            # Select winners
            winners = select_winners(challenge_id)
            
            # Mark challenge as completed
            c.execute("UPDATE challenges SET status = 'completed' WHERE id = ?", (challenge_id,))
            conn.commit()
            
            if winners:
                # Send winner notifications with exact message format
                for winner in winners:
                    try:
                        winner_text = f"""🎉🏆 CONGRATULATIONS! 🏆🎉

✨ You won {winner['prize_amount']:.1f} ⭐ and will be paid to your ID in 21 days
🔒 🚨 SECURITY WARNING 🚨 🔒
⚠️ ADMINS NEVER DM YOU!
⚠️ Beware of scammers and fake accounts
⚠️ Identity verification will be done in THIS BOT only
🏆 Your prize: {winner['prize_amount']:.1f} ⭐"""
                        await bot.send_message(winner['user_id'], winner_text)
                    except Exception as e:
                        logger.error(f"Error notifying winner {winner['user_id']}: {e}")
                
                # Create winners announcement post with real IDs
                winners_text = "🎉 <b>Challenge Winners Announcement!</b>\n\n"
                winners_text += f"🏆 Challenge: {challenge['title']}\n\n"
                winners_text += "🎊 Winners:\n"
                
                for winner in winners:
                    # Get winner's username or name from database - no numeric ID
                    winner_info = c.execute("SELECT username, first_name FROM users WHERE user_id = ?", (winner['user_id'],)).fetchone()
                    if winner_info and winner_info['username']:
                        winner_display = f"@{winner_info['username']}"
                    elif winner_info and winner_info['first_name']:
                        winner_display = winner_info['first_name']
                    else:
                        winner_display = "Anonymous User"
                    
                    winners_text += f"• {winner_display} - {winner['prize_amount']:.1f} ⭐\n"
                
                winners_text += f"\n🎁 Prizes will be transferred after 21 days"
                
                # Post winners announcement to channel
                try:
                    # Update challenge post to show it's ended
                    if challenge['post_message_id']:
                        try:
                            # Create disabled keyboard
                            ended_keyboard = InlineKeyboardMarkup(inline_keyboard=[
                                [
                                    InlineKeyboardButton(text="⛔ Challenge Ended", callback_data="challenge_ended"),
                                    InlineKeyboardButton(text="📊 Show Stats", callback_data=f"stats:{challenge_id}")
                                ]
                            ])
                            
                            await bot.edit_message_reply_markup(
                                chat_id=challenge['channel_id'],
                                message_id=challenge['post_message_id'],
                                reply_markup=ended_keyboard
                            )
                        except:
                            pass
                    
                    # Send winners announcement
                    winners_keyboard = InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(text="📊 Show Final Stats", callback_data=f"stats:{challenge_id}")]
                    ])
                    
                    await bot.send_message(
                        chat_id=challenge['channel_id'],
                        text=winners_text,
                        reply_markup=winners_keyboard
                    )
                    
                except Exception as e:
                    logger.error(f"Error posting winners: {e}")
                
                logger.info(f"Challenge {challenge_id} completed with {len(winners)} winners")
            
    except Exception as e:
        logger.error(f"Error conducting drawing for challenge {challenge_id}: {e}")

@dp.callback_query(F.data == "challenge_ended")
async def challenge_ended_popup(callback: CallbackQuery):
    """Show popup when challenge ended button is clicked"""
    await callback.answer("⛔️ This challenge has ended. Ticket purchase is not possible.", show_alert=True)

# --------------- MAIN ------------------

async def main():
    """Main function to run the bot"""
    logger.info("Starting ⭐ Challenge Bot...")
    
    # Initialize database
    init_database()
    
    # Start background tasks
    asyncio.create_task(check_expired_challenges())
    
    # Start polling
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())