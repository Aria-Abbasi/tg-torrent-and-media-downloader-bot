"""Finite-state machine states for the paste -> confirm -> progress flow."""

from aiogram.fsm.state import State, StatesGroup


class DownloadStates(StatesGroup):
    awaiting_url = State()
    choosing_format = State()
    confirming = State()
