"""
Telegram бот для управления сменами сотрудников
Один файл: tg.py
"""

import asyncio
import logging
from datetime import datetime, time, timedelta
from typing import Dict, List, Optional, Tuple
from dataclasses import dataclass, asdict
from enum import Enum
import json
import os
from pathlib import Path

from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, ReplyKeyboardMarkup, KeyboardButton
from aiogram.utils.keyboard import InlineKeyboardBuilder, ReplyKeyboardBuilder
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
import threading
from flask import Flask, render_template_string, request, redirect, url_for

# ==================== КОНФИГУРАЦИЯ ====================
TOKEN = "8751681700:AAFAms7I5S4DlMBr4sTrVZfsDDZpZlXxCe4"
ADMIN_ID = 5921789014

# ==================== МОДЕЛИ ДАННЫХ ====================
class ShiftStatus(Enum):
    PENDING = "pending"
    CONFIRMED = "confirmed"
    DECLINED = "declined"
    REPLACED = "replaced"

@dataclass
class Shift:
    start_time: str  # "05:55"
    end_time: str    # "19:05"
    days_off: int = 2
    reminder_start: str = "09:00"
    reminder_end: str = "20:00"
    reminder_interval: int = 0  # 0 = один раз, иначе часы
    is_active: bool = True

@dataclass
class Employee:
    id: int
    name: str
    phone: str
    username: str
    shifts: List[Shift]
    current_shift_index: int = 0
    last_shift_date: Optional[str] = None
    is_active: bool = True  # Добавлено поле для мягкого удаления

@dataclass
class ShiftSchedule:
    employee_id: int
    shift_date: str
    shift_index: int
    status: str = "pending"
    replacement_by: Optional[int] = None
    notification_sent: bool = False

# ==================== ХРАНИЛИЩЕ ДАННЫХ ====================
class DataStore:
    def __init__(self, filename="bot_data.json"):
        self.filename = filename
        self.employees: Dict[int, Employee] = {}
        self.schedules: List[ShiftSchedule] = []
        self.load_data()
    
    def load_data(self):
        """Загрузка данных из файла"""
        if os.path.exists(self.filename):
            try:
                with open(self.filename, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                    # Восстанавливаем employees
                    self.employees = {}
                    for emp_id, emp_data in data.get('employees', {}).items():
                        emp_id = int(emp_id)
                        shifts = []
                        for shift_data in emp_data.get('shifts', []):
                            shifts.append(Shift(**shift_data))
                        emp_data['shifts'] = shifts
                        self.employees[emp_id] = Employee(**emp_data)
                    
                    # Восстанавливаем schedules
                    self.schedules = []
                    for sched_data in data.get('schedules', []):
                        self.schedules.append(ShiftSchedule(**sched_data))
                    
                    print(f"✅ Данные загружены из {self.filename}")
            except Exception as e:
                print(f"❌ Ошибка загрузки данных: {e}")
    
    def save_data(self):
        """Сохранение данных в файл"""
        try:
            data = {
                "employees": {str(k): asdict(v) for k, v in self.employees.items()},
                "schedules": [asdict(s) for s in self.schedules]
            }
            with open(self.filename, 'w', encoding='utf-8') as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            print("✅ Данные сохранены")
        except Exception as e:
            print(f"❌ Ошибка сохранения данных: {e}")
    
    def delete_employee(self, employee_id: int, permanent: bool = False):
        """Удаление сотрудника"""
        if employee_id in self.employees:
            if permanent:
                # Полное удаление
                del self.employees[employee_id]
                # Удаляем все связанные смены
                self.schedules = [s for s in self.schedules if s.employee_id != employee_id]
            else:
                # Мягкое удаление (деактивация)
                self.employees[employee_id].is_active = False
            self.save_data()
            return True
        return False

# ==================== СОСТОЯНИЯ FSM ====================
class AddEmployee(StatesGroup):
    name = State()
    phone = State()
    username = State()
    shift_start = State()
    shift_end = State()
    days_off = State()
    reminder_start = State()
    reminder_end = State()
    reminder_interval = State()
    add_more_shifts = State()
    cycle_end = State()

class DeleteEmployee(StatesGroup):
    select_employee = State()
    confirm_delete = State()

# ==================== ИНИЦИАЛИЗАЦИЯ ====================
bot = Bot(token=TOKEN)
storage = MemoryStorage()
dp = Dispatcher(storage=storage)
scheduler = AsyncIOScheduler()
data_store = DataStore()

# ==================== КЛАВИАТУРЫ ====================
def get_main_keyboard(is_admin: bool = False):
    builder = ReplyKeyboardBuilder()
    if is_admin:
        builder.row(KeyboardButton(text="👥 Добавить сотрудника"))
        builder.row(KeyboardButton(text="🗑 Удалить сотрудника"))
        builder.row(KeyboardButton(text="📊 Отчет по сменам"))
        builder.row(KeyboardButton(text="📋 Список сотрудников"))
        builder.row(KeyboardButton(text="⚙️ Управление циклами"))
    else:
        builder.row(KeyboardButton(text="✅ Подтвердить смену"))
        builder.row(KeyboardButton(text="📋 Мои смены"))
    builder.row(KeyboardButton(text="❓ Помощь"))
    return builder.as_markup(resize_keyboard=True)

def get_employees_keyboard():
    """Клавиатура со списком сотрудников для удаления"""
    builder = InlineKeyboardBuilder()
    for emp_id, emp in data_store.employees.items():
        if emp.is_active:
            builder.row(
                InlineKeyboardButton(
                    text=f"{emp.name} (@{emp.username})",
                    callback_data=f"del_emp_{emp_id}"
                )
            )
    builder.row(InlineKeyboardButton(text="❌ Отмена", callback_data="del_cancel"))
    return builder.as_markup()

# ==================== ОСНОВНЫЕ КОМАНДЫ ====================
@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    user_id = message.from_user.id
    is_admin = (user_id == ADMIN_ID)
    
    if is_admin:
        await message.answer(
            "👋 Добро пожаловать в панель администратора!\n\n"
            "Я помогу вам управлять графиками сотрудников.\n"
            "Используйте кнопки ниже для навигации.",
            reply_markup=get_main_keyboard(is_admin=True)
        )
    else:
        # Проверяем, есть ли сотрудник в базе
        employee = None
        for emp in data_store.employees.values():
            if emp.id == user_id and emp.is_active:
                employee = emp
                break
        
        if employee:
            await message.answer(
                f"👋 Здравствуйте, {employee.name}!\n"
                "Я буду присылать уведомления о ваших сменах.",
                reply_markup=get_main_keyboard(is_admin=False)
            )
        else:
            await message.answer(
                "👋 Здравствуйте! Вы не зарегистрированы в системе.\n"
                "Обратитесь к администратору для регистрации."
            )

@dp.message(F.text == "❓ Помощь")
async def cmd_help(message: types.Message):
    help_text = (
        "🤖 **Как пользоваться ботом:**\n\n"
        "📱 **Для сотрудников:**\n"
        "• Я буду присылать уведомления о предстоящих сменах\n"
        "• Вы сможете подтверждать или отклонять выход на смену\n"
        "• Если не можете выйти, бот предложит коллегам вас подменить\n\n"
        "👑 **Для администратора:**\n"
        "• Добавляйте сотрудников с их графиками\n"
        "• Настраивайте циклы работы\n"
        "• Получайте отчеты, если смена остается без сотрудника"
    )
    await message.answer(help_text, parse_mode="Markdown")

# ==================== ДОБАВЛЕНИЕ СОТРУДНИКА ====================
@dp.message(F.text == "👥 Добавить сотрудника")
async def add_employee_start(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        await message.answer("У вас нет прав для этого действия.")
        return
    
    await message.answer("Введите имя сотрудника:")
    await state.set_state(AddEmployee.name)

@dp.message(AddEmployee.name)
async def add_employee_name(message: types.Message, state: FSMContext):
    await state.update_data(name=message.text)
    await message.answer("Введите номер телефона сотрудника:")
    await state.set_state(AddEmployee.phone)

@dp.message(AddEmployee.phone)
async def add_employee_phone(message: types.Message, state: FSMContext):
    await state.update_data(phone=message.text)
    await message.answer("Введите логин Telegram сотрудника (без @):")
    await state.set_state(AddEmployee.username)

@dp.message(AddEmployee.username)
async def add_employee_username(message: types.Message, state: FSMContext):
    await state.update_data(username=message.text)
    await message.answer(
        "Добавляем график работы.\n"
        "Введите время начала смены (например, 05:55):"
    )
    await state.set_state(AddEmployee.shift_start)

@dp.message(AddEmployee.shift_start)
async def add_shift_start(message: types.Message, state: FSMContext):
    try:
        datetime.strptime(message.text, "%H:%M")
        await state.update_data(shift_start=message.text)
        await message.answer("Введите время окончания смены (например, 19:05):")
        await state.set_state(AddEmployee.shift_end)
    except ValueError:
        await message.answer("Неверный формат. Используйте ЧЧ:ММ (например, 05:55)")

@dp.message(AddEmployee.shift_end)
async def add_shift_end(message: types.Message, state: FSMContext):
    try:
        datetime.strptime(message.text, "%H:%M")
        await state.update_data(shift_end=message.text)
        await message.answer("Сколько дней выходной после смены? (например, 2):")
        await state.set_state(AddEmployee.days_off)
    except ValueError:
        await message.answer("Неверный формат. Используйте ЧЧ:ММ (например, 19:05)")

@dp.message(AddEmployee.days_off)
async def add_days_off(message: types.Message, state: FSMContext):
    try:
        days = int(message.text)
        await state.update_data(days_off=days)
        await message.answer(
            "С какого времени присылать напоминания? (например, 09:00):"
        )
        await state.set_state(AddEmployee.reminder_start)
    except ValueError:
        await message.answer("Пожалуйста, введите число")

@dp.message(AddEmployee.reminder_start)
async def add_reminder_start(message: types.Message, state: FSMContext):
    try:
        datetime.strptime(message.text, "%H:%M")
        await state.update_data(reminder_start=message.text)
        await message.answer("До какого времени присылать напоминания? (например, 20:00):")
        await state.set_state(AddEmployee.reminder_end)
    except ValueError:
        await message.answer("Неверный формат. Используйте ЧЧ:ММ")

@dp.message(AddEmployee.reminder_end)
async def add_reminder_end(message: types.Message, state: FSMContext):
    try:
        datetime.strptime(message.text, "%H:%M")
        await state.update_data(reminder_end=message.text)
        
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Один раз", callback_data="interval_0")],
            [InlineKeyboardButton(text="Каждый час", callback_data="interval_1")],
            [InlineKeyboardButton(text="Каждые 2 часа", callback_data="interval_2")],
            [InlineKeyboardButton(text="Каждые 3 часа", callback_data="interval_3")]
        ])
        
        await message.answer(
            "Как часто присылать напоминания?",
            reply_markup=keyboard
        )
        await state.set_state(AddEmployee.reminder_interval)
    except ValueError:
        await message.answer("Неверный формат. Используйте ЧЧ:ММ")

@dp.callback_query(lambda c: c.data and c.data.startswith('interval_'))
async def add_reminder_interval(callback: types.CallbackQuery, state: FSMContext):
    interval = int(callback.data.split("_")[1])
    await state.update_data(reminder_interval=interval)
    
    # Создаем смену
    data = await state.get_data()
    shift = Shift(
        start_time=data['shift_start'],
        end_time=data['shift_end'],
        days_off=data['days_off'],
        reminder_start=data['reminder_start'],
        reminder_end=data['reminder_end'],
        reminder_interval=interval
    )
    
    # Сохраняем смену во временные данные
    if 'shifts' not in data:
        data['shifts'] = []
    data['shifts'].append(shift)
    await state.update_data(shifts=data['shifts'])
    
    # Спрашиваем, добавить еще смену
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Да, добавить еще", callback_data="add_more_yes")],
        [InlineKeyboardButton(text="❌ Нет, закончить", callback_data="add_more_no")]
    ])
    
    await callback.message.edit_text(
        "Смена добавлена. Хотите добавить еще одну смену для этого сотрудника?",
        reply_markup=keyboard
    )
    await state.set_state(AddEmployee.add_more_shifts)
    await callback.answer()

@dp.callback_query(lambda c: c.data and c.data.startswith('add_more_'))
async def add_more_shifts(callback: types.CallbackQuery, state: FSMContext):
    if callback.data == "add_more_yes":
        await callback.message.edit_text("Введите время начала следующей смены:")
        await state.set_state(AddEmployee.shift_start)
    else:
        await callback.message.edit_text("Укажите, до какого числа будет длиться цикл (например, 31.12.2024) или 'бессрочно':")
        await state.set_state(AddEmployee.cycle_end)
    await callback.answer()

@dp.message(AddEmployee.cycle_end)
async def add_cycle_end(message: types.Message, state: FSMContext):
    data = await state.get_data()
    
    # Генерируем ID для сотрудника
    new_id = max(data_store.employees.keys()) + 1 if data_store.employees else 1000
    
    # Создаем сотрудника
    employee = Employee(
        id=new_id,
        name=data['name'],
        phone=data['phone'],
        username=data['username'],
        shifts=data['shifts']
    )
    
    data_store.employees[employee.id] = employee
    data_store.save_data()
    
    await message.answer(
        f"✅ Сотрудник {employee.name} успешно добавлен!\n"
        f"Добавлено смен: {len(employee.shifts)}"
    )
    await state.clear()

# ==================== УДАЛЕНИЕ СОТРУДНИКА ====================
@dp.message(F.text == "🗑 Удалить сотрудника")
async def delete_employee_start(message: types.Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        await message.answer("У вас нет прав для этого действия.")
        return
    
    # Проверяем, есть ли сотрудники
    active_employees = [emp for emp in data_store.employees.values() if emp.is_active]
    
    if not active_employees:
        await message.answer("Нет активных сотрудников для удаления.")
        return
    
    await message.answer(
        "Выберите сотрудника для удаления:",
        reply_markup=get_employees_keyboard()
    )
    await state.set_state(DeleteEmployee.select_employee)

@dp.callback_query(lambda c: c.data and c.data.startswith('del_emp_'), DeleteEmployee.select_employee)
async def select_employee_to_delete(callback: types.CallbackQuery, state: FSMContext):
    emp_id = int(callback.data.replace('del_emp_', ''))
    
    if emp_id not in data_store.employees:
        await callback.message.edit_text("Сотрудник не найден.")
        await state.clear()
        await callback.answer()
        return
    
    employee = data_store.employees[emp_id]
    await state.update_data(employee_id=emp_id)
    
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ Да, удалить", callback_data="confirm_delete_yes"),
            InlineKeyboardButton(text="❌ Нет, отмена", callback_data="confirm_delete_no")
        ]
    ])
    
    await callback.message.edit_text(
        f"Вы уверены, что хотите удалить сотрудника?\n\n"
        f"👤 Имя: {employee.name}\n"
        f"📱 Телефон: {employee.phone}\n"
        f"📧 Username: @{employee.username}\n"
        f"📊 Всего смен: {len(employee.shifts)}\n\n"
        f"Это действие можно отменить (мягкое удаление).",
        reply_markup=keyboard
    )
    await state.set_state(DeleteEmployee.confirm_delete)
    await callback.answer()

@dp.callback_query(lambda c: c.data == "del_cancel", DeleteEmployee.select_employee)
async def cancel_delete(callback: types.CallbackQuery, state: FSMContext):
    await callback.message.edit_text("❌ Удаление отменено.")
    await state.clear()
    await callback.answer()

@dp.callback_query(lambda c: c.data.startswith('confirm_delete_'), DeleteEmployee.confirm_delete)
async def confirm_delete(callback: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    emp_id = data.get('employee_id')
    
    if callback.data == "confirm_delete_yes":
        if data_store.delete_employee(emp_id, permanent=False):
            employee = data_store.employees.get(emp_id)
            if employee:
                await callback.message.edit_text(
                    f"✅ Сотрудник {employee.name} успешно деактивирован!\n"
                    f"Он больше не будет получать уведомления."
                )
            else:
                await callback.message.edit_text("✅ Сотрудник успешно удален!")
        else:
            await callback.message.edit_text("❌ Ошибка при удалении сотрудника.")
    else:
        await callback.message.edit_text("❌ Удаление отменено.")
    
    await state.clear()
    await callback.answer()

# ==================== СПИСОК СОТРУДНИКОВ ====================
@dp.message(F.text == "📋 Список сотрудников")
async def show_employees_list(message: types.Message):
    if message.from_user.id != ADMIN_ID:
        await message.answer("У вас нет прав для этого действия.")
        return
    
    active_employees = [emp for emp in data_store.employees.values() if emp.is_active]
    inactive_employees = [emp for emp in data_store.employees.values() if not emp.is_active]
    
    if not active_employees and not inactive_employees:
        await message.answer("Нет сотрудников в базе.")
        return
    
    response = "📋 **Список сотрудников:**\n\n"
    
    if active_employees:
        response += "**Активные:**\n"
        for emp in active_employees:
            response += f"• {emp.name} (@{emp.username}) - {emp.phone}\n"
            response += f"  Смен: {len(emp.shifts)}\n"
    
    if inactive_employees:
        response += "\n**Деактивированные:**\n"
        for emp in inactive_employees:
            response += f"• {emp.name} (@{emp.username})\n"
    
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 Восстановить сотрудника", callback_data="restore_employee")]
    ])
    
    await message.answer(response, parse_mode="Markdown", reply_markup=keyboard)

@dp.callback_query(lambda c: c.data == "restore_employee")
async def restore_employee_start(callback: types.CallbackQuery):
    inactive_employees = [emp for emp in data_store.employees.values() if not emp.is_active]
    
    if not inactive_employees:
        await callback.message.edit_text("Нет деактивированных сотрудников.")
        await callback.answer()
        return
    
    builder = InlineKeyboardBuilder()
    for emp in inactive_employees:
        builder.row(
            InlineKeyboardButton(
                text=f"{emp.name} (@{emp.username})",
                callback_data=f"restore_{emp.id}"
            )
        )
    builder.row(InlineKeyboardButton(text="❌ Отмена", callback_data="restore_cancel"))
    
    await callback.message.edit_text(
        "Выберите сотрудника для восстановления:",
        reply_markup=builder.as_markup()
    )
    await callback.answer()

@dp.callback_query(lambda c: c.data and c.data.startswith('restore_'))
async def restore_employee(callback: types.CallbackQuery):
    emp_id = int(callback.data.replace('restore_', ''))
    
    if emp_id in data_store.employees:
        data_store.employees[emp_id].is_active = True
        data_store.save_data()
        
        employee = data_store.employees[emp_id]
        await callback.message.edit_text(
            f"✅ Сотрудник {employee.name} восстановлен!\n"
            f"Он снова будет получать уведомления."
        )
    else:
        await callback.message.edit_text("❌ Сотрудник не найден.")
    
    await callback.answer()

@dp.callback_query(lambda c: c.data == "restore_cancel")
async def restore_cancel(callback: types.CallbackQuery):
    await callback.message.edit_text("❌ Восстановление отменено.")
    await callback.answer()

# ==================== ОБРАБОТКА ПОДТВЕРЖДЕНИЙ ====================
@dp.callback_query(lambda c: c.data and c.data.startswith("shift_"))
async def handle_shift_confirmation(callback: types.CallbackQuery):
    try:
        _, schedule_idx, response = callback.data.split("_")
        schedule_idx = int(schedule_idx)
        
        if schedule_idx >= len(data_store.schedules):
            await callback.answer("Запись не найдена")
            return
        
        schedule = data_store.schedules[schedule_idx]
        
        if response == "yes":
            schedule.status = "confirmed"
            await callback.message.edit_text(
                f"✅ Спасибо! Вы подтвердили выход на смену"
            )
        else:
            schedule.status = "declined"
            await callback.message.edit_text(
                f"❌ Вы отказались от смены.\n"
                "Ищем замену..."
            )
            # Запускаем поиск замены
            await find_replacement(schedule_idx)
        
        data_store.save_data()
        await callback.answer()
    except Exception as e:
        await callback.answer(f"Ошибка: {e}")

async def find_replacement(schedule_idx: int):
    """Поиск замены для отказавшегося сотрудника"""
    schedule = data_store.schedules[schedule_idx]
    employee = data_store.employees.get(schedule.employee_id)
    if not employee:
        return
    
    # Ищем других сотрудников
    potential_replacements = []
    for emp_id, emp in data_store.employees.items():
        if emp_id == schedule.employee_id or not emp.is_active:
            continue
        potential_replacements.append(emp)
    
    # Отправляем запросы
    for emp in potential_replacements[:3]:
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Могу подменить", 
                    callback_data=f"replace_{schedule_idx}_{emp.id}"
                ),
                InlineKeyboardButton(
                    text="❌ Не могу", 
                    callback_data=f"skip_replace_{schedule_idx}_{emp.id}"
                )
            ]
        ])
        
        try:
            await bot.send_message(
                emp.id,
                f"🔄 Коллега {employee.name} не может выйти на смену.\n"
                f"Можете его подменить?",
                reply_markup=keyboard
            )
        except:
            continue

@dp.callback_query(lambda c: c.data and c.data.startswith("replace_"))
async def handle_replacement(callback: types.CallbackQuery):
    try:
        _, schedule_idx, emp_id = callback.data.split("_")
        schedule_idx = int(schedule_idx)
        emp_id = int(emp_id)
        
        if schedule_idx >= len(data_store.schedules):
            await callback.answer("Запись не найдена")
            return
        
        schedule = data_store.schedules[schedule_idx]
        
        # Проверяем, не нашелся ли уже заменитель
        if schedule.status == "replaced":
            await callback.message.edit_text(
                "🙏 Спасибо, что не отказали, но другой сотрудник уже согласился подменить."
            )
            await callback.answer()
            return
        
        # Назначаем замену
        schedule.status = "replaced"
        schedule.replacement_by = emp_id
        data_store.save_data()
        
        await callback.message.edit_text(
            "✅ Спасибо! Вы назначены заменой на эту смену."
        )
        
        # Уведомляем администратора
        replacer = data_store.employees.get(emp_id)
        if replacer:
            await bot.send_message(
                ADMIN_ID,
                f"🔄 Найдена замена!\n"
                f"Сотрудник {replacer.name} согласился подменить"
            )
        
        await callback.answer()
    except Exception as e:
        await callback.answer(f"Ошибка: {e}")

# ==================== ОТЧЕТЫ ДЛЯ АДМИНА ====================
@dp.message(F.text == "📊 Отчет по сменам")
async def show_report(message: types.Message):
    if message.from_user.id != ADMIN_ID:
        await message.answer("У вас нет прав для этого действия.")
        return
    
    if not data_store.schedules:
        await message.answer("Нет запланированных смен.")
        return
    
    total_shifts = len(data_store.schedules)
    confirmed = sum(1 for s in data_store.schedules if s.status == "confirmed")
    declined = sum(1 for s in data_store.schedules if s.status == "declined")
    pending = sum(1 for s in data_store.schedules if s.status == "pending")
    replaced = sum(1 for s in data_store.schedules if s.status == "replaced")
    
    report = (
        f"📊 **Отчет по сменам:**\n\n"
        f"👥 Всего смен: {total_shifts}\n"
        f"✅ Подтверждено: {confirmed}\n"
        f"❌ Отказов: {declined}\n"
        f"🔄 Замен: {replaced}\n"
        f"⏳ Ожидают ответа: {pending}\n\n"
    )
    
    if declined > 0 and replaced == 0:
        report += "⚠️ **ВНИМАНИЕ!** Есть отказы без замен!"
    
    await message.answer(report, parse_mode="Markdown")

# ==================== ПЛАНИРОВЩИК ЗАДАЧ ====================
async def check_upcoming_shifts():
    """Проверка предстоящих смен и отправка напоминаний"""
    now = datetime.now()
    tomorrow = now + timedelta(days=1)
    tomorrow_str = tomorrow.strftime("%Y-%m-%d")
    
    for employee in data_store.employees.values():
        if not employee.is_active:
            continue  # Пропускаем неактивных сотрудников
            
        # Проверяем, есть ли уже смена на завтра
        existing = False
        for s in data_store.schedules:
            if s.employee_id == employee.id and s.shift_date == tomorrow_str:
                existing = True
                break
        
        if not existing and employee.shifts:
            # Создаем новую смену
            schedule = ShiftSchedule(
                employee_id=employee.id,
                shift_date=tomorrow_str,
                shift_index=employee.current_shift_index,
                status="pending"
            )
            data_store.schedules.append(schedule)
            
            # Отправляем уведомление
            shift = employee.shifts[employee.current_shift_index]
            keyboard = InlineKeyboardMarkup(inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="✅ Выйду", 
                        callback_data=f"shift_{len(data_store.schedules)-1}_yes"
                    ),
                    InlineKeyboardButton(
                        text="❌ Не выйду", 
                        callback_data=f"shift_{len(data_store.schedules)-1}_no"
                    )
                ]
            ])
            
            try:
                await bot.send_message(
                    employee.id,
                    f"⚠️ Напоминание: завтра ({tomorrow.strftime('%d.%m.%Y')}) "
                    f"вам на смену с {shift.start_time} до {shift.end_time} по Москве.\n"
                    f"Вы выходите?",
                    reply_markup=keyboard
                )
            except:
                print(f"Не удалось отправить сообщение сотруднику {employee.id}")
    
    data_store.save_data()

def setup_scheduler():
    """Настройка планировщика задач"""
    scheduler.add_job(
        check_upcoming_shifts,
        CronTrigger(hour=9, minute=0),  # Каждый день в 9:00
        id="check_shifts"
    )
    scheduler.start()

# ==================== ВЕБ-ПАНЕЛЬ (FLASK) ====================
app = Flask(__name__)

HTML_TEMPLATE = '''
<!DOCTYPE html>
<html>
<head>
    <title>Панель управления графиками</title>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <style>
        body {
            font-family: Arial, sans-serif;
            margin: 0;
            padding: 20px;
            background: #f5f5f5;
        }
        .container {
            max-width: 1200px;
            margin: 0 auto;
        }
        .header {
            background: #2c3e50;
            color: white;
            padding: 20px;
            border-radius: 10px;
            margin-bottom: 20px;
        }
        .stats {
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
            gap: 20px;
            margin-bottom: 30px;
        }
        .stat-card {
            background: white;
            padding: 20px;
            border-radius: 10px;
            box-shadow: 0 2px 5px rgba(0,0,0,0.1);
        }
        .stat-number {
            font-size: 2em;
            font-weight: bold;
            color: #3498db;
        }
        .employees-list {
            background: white;
            padding: 20px;
            border-radius: 10px;
            box-shadow: 0 2px 5px rgba(0,0,0,0.1);
        }
        .employee-item {
            border-bottom: 1px solid #eee;
            padding: 10px 0;
        }
        .employee-name {
            font-weight: bold;
            color: #2c3e50;
        }
        .shift-badge {
            display: inline-block;
            padding: 3px 8px;
            border-radius: 3px;
            font-size: 0.9em;
            margin: 2px;
            background: #3498db;
            color: white;
        }
        .button {
            background: #3498db;
            color: white;
            padding: 10px 20px;
            border: none;
            border-radius: 5px;
            cursor: pointer;
            text-decoration: none;
            display: inline-block;
        }
        .button:hover {
            background: #2980b9;
        }
        .delete-btn {
            background: #e74c3c;
        }
        .delete-btn:hover {
            background: #c0392b;
        }
    </style>
</head>
<body>
    <div class="container">
        <div class="header">
            <h1>👥 Панель управления графиками</h1>
            <p>Управление сотрудниками и сменами</p>
        </div>
        
        <div class="stats">
            <div class="stat-card">
                <h3>Всего сотрудников</h3>
                <div class="stat-number">{{ total_employees }}</div>
            </div>
            <div class="stat-card">
                <h3>Активных смен</h3>
                <div class="stat-number">{{ total_shifts }}</div>
            </div>
            <div class="stat-card">
                <h3>Ожидают ответа</h3>
                <div class="stat-number">{{ pending_shifts }}</div>
            </div>
        </div>
        
        <div class="employees-list">
            <h2>👥 Сотрудники</h2>
            {% for emp in employees %}
            <div class="employee-item">
                <div class="employee-name">
                    {{ emp.name }} 
                    {% if not emp.is_active %}
                    (деактивирован)
                    {% endif %}
                </div>
                <div>Телефон: {{ emp.phone }}</div>
                <div>Username: @{{ emp.username }}</div>
                <div>Графики:</div>
                {% for shift in emp.shifts %}
                <span class="shift-badge">🕐 {{ shift.start_time }}-{{ shift.end_time }}</span>
                {% endfor %}
            </div>
            {% endfor %}
        </div>
        
        <div style="margin-top: 20px;">
            <a href="/add_employee" class="button">➕ Добавить сотрудника</a>
        </div>
    </div>
</body>
</html>
'''

@app.route('/')
def web_index():
    """Главная страница веб-панели"""
    pending_shifts = sum(1 for s in data_store.schedules if s.status == "pending")
    
    return render_template_string(
        HTML_TEMPLATE,
        total_employees=len(data_store.employees),
        total_shifts=len(data_store.schedules),
        pending_shifts=pending_shifts,
        employees=list(data_store.employees.values())
    )

@app.route('/add_employee', methods=['GET', 'POST'])
def web_add_employee():
    """Добавление сотрудника через веб"""
    if request.method == 'POST':
        # Создаем смену
        shift = Shift(
            start_time=request.form['start_time'],
            end_time=request.form['end_time'],
            days_off=int(request.form['days_off'])
        )
        
        # Создаем сотрудника
        new_id = max(data_store.employees.keys()) + 1 if data_store.employees else 1000
        
        employee = Employee(
            id=new_id,
            name=request.form['name'],
            phone=request.form['phone'],
            username=request.form['username'],
            shifts=[shift]
        )
        
        data_store.employees[employee.id] = employee
        data_store.save_data()
        
        return redirect(url_for('web_index'))
    
    return '''
    <!DOCTYPE html>
    <html>
    <head>
        <title>Добавление сотрудника</title>
        <meta charset="utf-8">
        <style>
            body { font-family: Arial; padding: 20px; background: #f5f5f5; }
            .form-container {
                max-width: 500px;
                margin: 0 auto;
                background: white;
                padding: 30px;
                border-radius: 10px;
                box-shadow: 0 2px 5px rgba(0,0,0,0.1);
            }
            .form-group {
                margin-bottom: 15px;
            }
            label {
                display: block;
                margin-bottom: 5px;
                font-weight: bold;
            }
            input, select {
                width: 100%;
                padding: 8px;
                border: 1px solid #ddd;
                border-radius: 4px;
                box-sizing: border-box;
            }
            button {
                background: #3498db;
                color: white;
                padding: 10px 20px;
                border: none;
                border-radius: 5px;
                cursor: pointer;
            }
            button:hover {
                background: #2980b9;
            }
        </style>
    </head>
    <body>
        <div class="form-container">
            <h2>➕ Добавление нового сотрудника</h2>
            <form method="POST">
                <div class="form-group">
                    <label>Имя:</label>
                    <input type="text" name="name" required>
                </div>
                <div class="form-group">
                    <label>Телефон:</label>
                    <input type="text" name="phone" required>
                </div>
                <div class="form-group">
                    <label>Логин Telegram:</label>
                    <input type="text" name="username" required>
                </div>
                <div class="form-group">
                    <label>Время начала смены:</label>
                    <input type="time" name="start_time" required>
                </div>
                <div class="form-group">
                    <label>Время окончания смены:</label>
                    <input type="time" name="end_time" required>
                </div>
                <div class="form-group">
                    <label>Дней выходной:</label>
                    <input type="number" name="days_off" value="2" required>
                </div>
                <button type="submit">Сохранить</button>
                <a href="/" style="margin-left: 10px;">Отмена</a>
            </form>
        </div>
    </body>
    </html>
    '''

def run_flask():
    """Запуск Flask в отдельном потоке"""
    app.run(host='0.0.0.0', port=5000, debug=False, use_reloader=False)

# ==================== ЗАПУСК БОТА ====================
async def main():
    """Главная функция"""
    # Запускаем планировщик
    setup_scheduler()
    
    # Запускаем Flask в отдельном потоке
    flask_thread = threading.Thread(target=run_flask, daemon=True)
    flask_thread.start()
    print("🌐 Веб-панель доступна по адресу: http://localhost:5000")
    
    # Запускаем бота
    print("🤖 Бот запущен...")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())