# Chatbot Intent Classification Documentation

This document explains how the chatbot understands user queries and decides how to respond. The system uses a **Hybrid Two-Stage Classification** process to ensure accuracy and contextual awareness.

## System Overview

The intent classification happens in two levels:
1.  **Level 1: Orchestrator Routing (LLM-based)** - Decides *which system* should handle the query.
2.  **Level 2: SLM Intent Classification (Keyword-based)** - Decides *what data* to fetch if the query is routed to the Specialized Logic Module (SLM).

---

## Level 1: Orchestrator Routing

The **Orchestrator** is the "brain" that receives every user message first. It uses a lightweight Large Language Model (`gpt-4o-mini`) to analyze the query and the **recent conversation history**.

It routes the request to one of three systems:

| System | Purpose | Examples |
| :--- | :--- | :--- |
| **SLM (Specialized Logic Module)** | **Data-driven queries.** Used when the user asks for specific database information (Tasks, Team, Attendance, Leaves). | "Show my tasks", "Who is in my team?", "What are those?" |
| **RAG (Retrieval Augmented Generation)** | **Policy & Docs.** Used for general questions about company policies or handbooks. | "What is the leave policy?", "How to submit expenses?" |
| **LLM (General AI)** | **General Chat.** Used for creative writing, emails, or chit-chat. | "Draft an email", "What is the capital of France?" |

### Context Awareness
The Orchestrator checks the last 2 messages from the **Chat Inventory**. If the user asks a follow-up question (e.g., *"What are those?"* or *"Who is he?"*), the Orchestrator sees that the previous topic was handled by SLM and **routes the follow-up to SLM** as well.

---

## Level 2: SLM Intent Classification

When a query reaches the **SLM**, it must determine exactly which database table to query. This is done via **Deterministic Keyword Matching** in the function `classify_intent`.

The system checks for keywords in a specific **priority order**. The first match wins.

### Intent Priority Table

| Priority | Intent Name | Trigger Keywords (Partial Match) | Description |
| :--- | :--- | :--- | :--- |
| 1 | `help` | "what can you", "help me", "capabilities" | Returns a list of what the bot can do. |
| 2 | `get_profile` | "my profile", "about me", "who am i" | Fetches user's own profile info. |
| 3 | `get_team_task_summary` | "who has more task", "workload", "most task" | Compares specific task counts across the team. |
| 4 | `get_person_tasks` | "does X have", "X's task", "tasks for X" | **Dynamic**: Extracts a person's name (e.g., "Sudheer") and fetches their specific tasks. |
| 5 | `get_team_members` | "my team", "colleague", "who is in" | Lists logic-linked team members. |
| 6 | `get_all_employees` | "all employee", "everyone", "staff" | (Manager only) Lists all employees. |
| 7 | `get_tasks` | "task", "todo", "pending", "my work" | Lists the *current user's* tasks. |
| 8 | `get_attendance` | "attendance", "clock in", "absent" | Fetches recent attendance logs. |
| 9 | `get_leaves` | "leave", "vacation", "pto", "day off" | Fetches leave balance/history. |
| 10 | `get_announcements` | "announcement", "news", "notice" | Fetches recent company announcements. |
| 11 | `get_projects` | "project", "my project" | Lists assigned projects. |
| 12 | `greeting` | "hello", "hi", "thanks" | Returns a polite, context-aware greeting. |
| **Default** | `general_chat` | *No match found* | Triggers **Memory Recovery** (see below). |

---

## Memory & Context Recovery

If the classification falls through to `general_chat` (the Default), the system performs a **Context Check**:

1.  It checks the **Active Context** in the `ChatInventory`.
2.  If the user was previously discussing a specific entity (e.g., `last_entity_type` = `person_tasks` for "Sudheer"), the system **automatically re-fetches that data**.
3.  This allows questions like *"What are those?"* to be answered accurately, as the system re-loads the task list it just talked about into the LLM's prompt.

### Example Flow:
1.  **User**: "How many tasks does Sudheer have?"
    *   **Orchestrator**: Routes to `slm`.
    *   **SLM**: Classifies as `get_person_tasks`. Fetches Sudheer's tasks.
    *   **Response**: "Sudheer has 2 tasks." (Saves context: `Sudheer`)
2.  **User**: "What are those?"
    *   **Orchestrator**: Sees history ("Sudheer has 2 tasks"), routes to `slm`.
    *   **SLM**: Matches no keywords -> `general_chat`.
    *   **Context Check**: Sees `last_entity_type` is `person_tasks` (Sudheer).
    *   **Action**: Re-fetches Sudheer's tasks.
    *   **Response**: "Those tasks are Task A and Task B."
