"""
Unified Modal Gateway Server
Combines SLM, LLM (OpenAI), and RAG backends into a single FastAPI application.
All routes available at the root level - no mounting needed.
Runs on port 8035.
"""

import uvicorn
import os
import sys
import json
import re
from dotenv import load_dotenv

# Set working directory to the script's directory
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
os.chdir(SCRIPT_DIR)

# Load environment variables from the script's directory explicitly
env_path = os.path.join(SCRIPT_DIR, '.env')
load_dotenv(env_path)

from fastapi import FastAPI, HTTPException, BackgroundTasks, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from typing import Optional, Dict, Any, List
import requests
from typing import Optional, Dict, Any, List
import json
import re
import requests
import logging
import io

# Setup logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# =============================================================================
# CONFIGURATION
# =============================================================================
TOGETHER_API_KEY = os.getenv("TOGETHER_API_KEY")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
SUPABASE_URL = os.getenv("SUPABASE_URL", "https://ppptzmmecvjuvbulvddh.supabase.co")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")
SUPABASE_SERVICE_ROLE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY") or SUPABASE_KEY
PORT = int(os.getenv("PORT", 8035))

# Initialize external clients
from together import Together
from openai import OpenAI

together_client = Together(api_key=TOGETHER_API_KEY)
openai_client = OpenAI(api_key=OPENAI_API_KEY)

# =============================================================================
# MAIN APP
# =============================================================================
app = FastAPI(title="Modal Gateway - Unified Server", version="2.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# =============================================================================
# HEALTH ENDPOINTS
# =============================================================================
@app.get("/")
async def root():
    return {"message": "Modal Gateway - Unified Server", "status": "running", "port": PORT}

@app.get("/health")
async def health():
    return {"status": "ok", "services": ["slm", "llm", "rag"]}

@app.get("/slm/health")
async def slm_health():
    return {"status": "ok", "service": "SLM Backend"}

@app.get("/llm/health")
async def llm_health():
    return {"status": "ok", "service": "LLM Backend (OpenAI)"}

@app.get("/rag/health")
async def rag_health():
    return {"status": "ok", "service": "RAG Backend"}

# =============================================================================
# SIMPLE SUPABASE CLIENT
# =============================================================================
class SimpleSupabaseClient:
    def __init__(self, url, key):
        self.url = url
        self.headers = {
            "apikey": key,
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Prefer": "return=representation"
        }
    
    def table(self, name):
        return SimpleSupabaseQuery(self.url, dict(self.headers), name)
    
    def rpc(self, name, params):
        url = f"{self.url}/rest/v1/rpc/{name}"
        resp = requests.post(url, headers=self.headers, json=params)
        if resp.status_code == 200:
            return type('Response', (), {'data': resp.json()})()
        return type('Response', (), {'data': []})()

class SimpleSupabaseQuery:
    def __init__(self, base_url, headers, table):
        self.url = f"{base_url}/rest/v1/{table}"
        self.headers = headers
        self.params = {}
        self.method = "GET"
        self.json_data = None

    def select(self, *columns):
        self.method = "GET"
        cols = ",".join(columns) if columns else "*"
        self.params["select"] = cols
        return self

    def eq(self, column, value):
        self.params[f"{column}"] = f"eq.{value}"
        return self

    def ilike(self, column, value):
        self.params[f"{column}"] = f"ilike.{value}"
        return self

    def limit(self, count):
        self.headers["Range-Unit"] = "items"
        self.headers["Range"] = f"0-{count-1}"
        self.params["limit"] = count
        return self

    def order(self, column, desc=False):
        direction = "desc" if desc else "asc"
        self.params["order"] = f"{column}.{direction}"
        return self
    
    def in_(self, column, values):
        """Filter by column IN (values)"""
        if values:
            # PostgREST format for IN: column=in.(val1,val2,val3)
            values_str = ",".join([str(v) for v in values])
            self.params[f"{column}"] = f"in.({values_str})"
        return self

    def insert(self, data):
        self.method = "POST"
        self.json_data = data
        self.headers["Prefer"] = "return=representation"
        return self

    def update(self, data):
        self.method = "PATCH"
        self.json_data = data
        self.headers["Prefer"] = "return=representation"
        return self

    def execute(self):
        try:
            if self.method == "GET":
                resp = requests.get(self.url, headers=self.headers, params=self.params)
            elif self.method == "POST":
                resp = requests.post(self.url, headers=self.headers, json=self.json_data, params=self.params)
            elif self.method == "PATCH":
                resp = requests.patch(self.url, headers=self.headers, json=self.json_data, params=self.params)
            
            resp.raise_for_status()
            return type('Response', (), {'data': resp.json()})()
        except Exception as e:
            logger.error(f"Supabase Error: {e}")
            return type('Response', (), {'data': []})()

# Supabase client is already initialized above with defaults/env

# Initialize Supabase client
# Use Service Role Key if available to bypass RLS for admin/chatbot queries
supabase_key_to_use = SUPABASE_SERVICE_ROLE_KEY if SUPABASE_SERVICE_ROLE_KEY else SUPABASE_KEY
supabase = SimpleSupabaseClient(SUPABASE_URL, supabase_key_to_use)

# =============================================================================
# CHAT INVENTORY (Memory & Context System)
# =============================================================================
class ChatInventory:
    def __init__(self):
        # Stores session history: {user_id: [{"role": "user", "content": "..."}, ...]}
        self.sessions = {}
        # Stores active context (e.g., last_entity_discussed): {user_id: {"entity_type": "person", "entity_id": "..."}}
        self.context_inventory = {}

    def get_history(self, user_id: str, limit: int = 6) -> List[Dict]:
        """Get recent conversation history for a user"""
        if not user_id:
            return []
        history = self.sessions.get(user_id, [])
        return history[-limit:]  # Return last N messages

    def add_interaction(self, user_id: str, query: str, response: str, context_meta: Dict = None):
        """Add a complete interaction to the history"""
        if not user_id:
            return
        
        if user_id not in self.sessions:
            self.sessions[user_id] = []
            self.context_inventory[user_id] = {}
        
        # ONLY add to history if content exists
        if query or response:
            self.sessions[user_id].append({"role": "user", "content": query})
            self.sessions[user_id].append({"role": "assistant", "content": response})
        
        # Update context inventory if metadata provided
        if context_meta:
            self.context_inventory[user_id].update(context_meta)
            logger.info(f"Updated context for {user_id}: {context_meta}")

    def get_active_context(self, user_id: str) -> str:

        """Get a summary of the active context for this user"""
        if not user_id or user_id not in self.context_inventory:
            return "No active context."
        
        ctx = self.context_inventory[user_id]
        context_str = []
        if "last_person_discussed" in ctx:
            context_str.append(f"Last discussed person: {ctx['last_person_discussed']}")
        if "last_entity_type" in ctx:
            context_str.append(f"Current topic: {ctx['last_entity_type']}")
            
        return " | ".join(context_str) if context_str else "No specific active context."

# Initialize global inventory
chat_inventory = ChatInventory()

# =============================================================================
# SLM ENDPOINTS (Main Chatbot - DATA GROUNDED)
# =============================================================================
from typing import Union

class SLMQueryRequest(BaseModel):
    query: str
    user_id: Optional[Union[str, int]] = None
    user_role: Optional[str] = "consultant"
    team_id: Optional[Union[str, int]] = None
    project_id: Optional[Union[str, int]] = None
    context: Optional[Dict[str, Any]] = None

class SLMQueryResponse(BaseModel):
    response: str
    action: Optional[str] = None
    data: Optional[Dict[str, Any]] = None

# Button Suggestion Models
class ButtonSuggestion(BaseModel):
    label: str
    query: str
    category: str
    priority: int = 5

class ButtonSuggestionRequest(BaseModel):
    user_id: str
    route: str
    context: Optional[Dict[str, Any]] = None
    role: Optional[str] = "employee"

class ButtonClickTrack(BaseModel):
    user_id: str
    button_label: str
    button_query: str
    button_category: str
    route: str

# -----------------------------------------------------------------------------
# DATABASE QUERY HELPERS (to ground LLM responses in real data)
# -----------------------------------------------------------------------------
async def fetch_user_profile(user_id: str) -> Dict[str, Any]:
    """Fetch user's profile including team_id and org_id"""
    try:
        if not user_id:
            return {}
        result = supabase.table("profiles").select("*").eq("id", user_id).limit(1).execute()
        if result.data:
            profile = result.data[0]
            if not profile.get("org_id"):
                logger.warning(f"User {user_id} has no org_id in profile")
            return profile
        return {}
    except Exception as e:
        logger.error(f"Error fetching user profile: {e}")
        return {}

async def fetch_organization_hierarchy(org_id: str) -> Dict[str, Any]:
    """Fetch organization details and hierarchy"""
    try:
        if not org_id:
            return {}
        
        # Fetch organization details
        org_result = supabase.table("organizations").select("*").eq("id", org_id).limit(1).execute()
        if not org_result.data:
            return {}
        
        org = org_result.data[0]
        
        # Fetch all employees in this organization
        employees_result = supabase.table("profiles").select("team_id, role").eq("org_id", org_id).execute()
        
        # Count employees by role
        roles = {}
        if employees_result.data:
            for profile in employees_result.data:
                role = profile.get("role", "Unknown")
                roles[role] = roles.get(role, 0) + 1
        
        return {
            "organization": org,
            "employee_count": len(employees_result.data) if employees_result.data else 0,
            "roles_breakdown": roles
        }
    except Exception as e:
        logger.error(f"Error fetching organization hierarchy: {e}")
        return {}

async def fetch_team_members(team_id: str = None, project_id: str = None) -> List[Dict]:
    """Fetch team members by team_id or project_id"""
    try:
        # Try by team_id first
        if team_id:
            result = supabase.table("profiles").select("id, full_name, role, email").eq("team_id", team_id).execute()
            if result.data:
                return result.data
        
        # If no team_id or empty result, try project_members
        if project_id:
            # Get user IDs from project_members
            pm_result = supabase.table("project_members").select("user_id").eq("project_id", project_id).execute()
            if pm_result.data:
                user_ids = [pm["user_id"] for pm in pm_result.data if pm.get("user_id")]
                if user_ids:
                    # Fetch profiles for those users
                    profiles_result = supabase.table("profiles").select("id, full_name, role, email").in_("id", user_ids).execute()
                    if profiles_result.data:
                        return profiles_result.data
        
        # Fallback: get all profiles (for demo purposes, limit to 20)
        result = supabase.table("profiles").select("id, full_name, role, email").limit(20).execute()
        return result.data if result.data else []
        
    except Exception as e:
        logger.error(f"Error fetching team members: {e}")
        return []

async def fetch_all_employees(org_id: str = None) -> List[Dict]:
    """Fetch all employees/profiles, optionally filtered by org_id"""
    try:
        query = supabase.table("profiles").select("id, full_name, role, email")
        if org_id:
            query = query.eq("org_id", org_id)
        result = query.limit(50).execute()
        return result.data if result.data else []
    except Exception as e:
        logger.error(f"Error fetching employees: {e}")
        return []

async def fetch_user_tasks(user_id: str) -> List[Dict]:
    """Fetch tasks assigned to the user"""
    try:
        if not user_id:
            return []
        result = supabase.table("tasks").select("*").eq("assigned_to", user_id).limit(20).execute()
        return result.data if result.data else []
    except Exception as e:
        logger.error(f"Error fetching tasks: {e}")
        return []

async def fetch_all_tasks(project_id: str = None) -> List[Dict]:
    """Fetch all tasks, optionally filtered by project"""
    try:
        query = supabase.table("tasks").select("*")
        if project_id:
            query = query.eq("project_id", project_id)
        result = query.limit(30).execute()
        return result.data if result.data else []
    except Exception as e:
        logger.error(f"Error fetching all tasks: {e}")
        return []

async def fetch_user_attendance(user_id: str) -> List[Dict]:
    """Fetch attendance records for the user"""
    try:
        if not user_id:
            return []
        result = supabase.table("attendance").select("*").eq("employee_id", user_id).order("date", desc=True).limit(10).execute()
        return result.data if result.data else []
    except Exception as e:
        logger.error(f"Error fetching attendance: {e}")
        return []

async def fetch_user_leaves(user_id: str) -> List[Dict]:
    """Fetch leave records for the user"""
    try:
        if not user_id:
            return []
        result = supabase.table("leaves").select("*").eq("employee_id", user_id).order("created_at", desc=True).limit(10).execute()
        return result.data if result.data else []
    except Exception as e:
        logger.error(f"Error fetching leaves: {e}")
        return []

async def fetch_announcements(team_id: str = None) -> List[Dict]:
    """Fetch recent announcements"""
    try:
        result = supabase.table("announcements").select("*").order("created_at", desc=True).limit(10).execute()
        return result.data if result.data else []
    except Exception as e:
        logger.error(f"Error fetching announcements: {e}")
        return []

async def fetch_projects(user_id: str = None) -> List[Dict]:
    """Fetch projects for a user"""
    try:
        if user_id:
            # Get project IDs from project_members
            pm_result = supabase.table("project_members").select("project_id").eq("user_id", user_id).execute()
            if pm_result.data:
                project_ids = [pm["project_id"] for pm in pm_result.data if pm.get("project_id")]
                if project_ids:
                    result = supabase.table("projects").select("*").in_("id", project_ids).execute()
                    return result.data if result.data else []
        # Fallback to all projects
        result = supabase.table("projects").select("*").limit(20).execute()
        return result.data if result.data else []
    except Exception as e:
        logger.error(f"Error fetching projects: {e}")
        return []

async def fetch_overdue_tasks(project_id: str = None, user_id: str = None) -> List[Dict]:
    """Fetch tasks that are marked is_overdue=True"""
    try:
        query = supabase.table("tasks").select("*").eq("is_overdue", True)
        if project_id:
            query = query.eq("project_id", project_id)
        if user_id:
            query = query.eq("assigned_to", user_id)
        result = query.limit(20).execute()
        return result.data if result.data else []
    except Exception as e:
        logger.error(f"Error fetching overdue tasks: {e}")
        return []

async def fetch_extension_requests(org_id: str = None) -> List[Dict]:
    """Fetch pending extension requests"""
    try:
        query = supabase.table("extension_requests").select("*, tasks(title), profiles:requested_by(full_name)")
        if org_id:
            query = query.eq("org_id", org_id)
        query = query.eq("status", "pending")
        result = query.order("created_at", desc=True).limit(20).execute()
        return result.data if result.data else []
    except Exception as e:
        logger.error(f"Error fetching extension requests: {e}")
        return []

async def fetch_team_task_summary(team_id: str = None, project_id: str = None) -> List[Dict]:
    """Fetch task count per team member"""
    try:
        # First get all team members
        team_members = await fetch_team_members(team_id=team_id, project_id=project_id)
        if not team_members:
            return []
        
        # For each member, count their tasks
        summary = []
        for member in team_members:
            member_id = member.get("id")
            member_name = member.get("full_name", "Unknown")
            
            # Get tasks for this member
            tasks_result = supabase.table("tasks").select("id, status").eq("assigned_to", str(member_id)).execute()
            tasks = tasks_result.data if tasks_result.data else []
            
            total_tasks = len(tasks)
            completed = len([t for t in tasks if t.get("status") == "completed"])
            pending = len([t for t in tasks if t.get("status") in ["pending", "in_progress", "todo"]])
            
            summary.append({
                "name": member_name,
                "id": member_id,
                "total_tasks": total_tasks,
                "completed": completed,
                "pending": pending
            })
        
        # Sort by total tasks descending
        summary.sort(key=lambda x: x["total_tasks"], reverse=True)
        return summary
        
    except Exception as e:
        logger.error(f"Error fetching team task summary: {e}")
        return []

async def fetch_person_by_name(name: str) -> Dict:
    """Find a person by partial name match"""
    try:
        # Use ilike for case-insensitive partial match
        result = supabase.table("profiles").select("*").ilike("full_name", f"%{name}%").limit(1).execute()
        if result.data:
            return result.data[0]
        return {}
    except Exception as e:
        logger.error(f"Error finding person by name: {e}")
        return {}

async def fetch_tasks_for_person(person_id: str) -> List[Dict]:
    """Fetch all tasks for a specific person"""
    try:
        if not person_id:
            return []
        result = supabase.table("tasks").select("*").eq("assigned_to", str(person_id)).execute()
        return result.data if result.data else []
    except Exception as e:
        logger.error(f"Error fetching tasks for person: {e}")
        return []

def extract_person_name_from_query(query: str) -> str:
    """Extract a person's name from the query"""
    query_lower = query.lower()
    # Common patterns: "how many tasks does X have", "what are X's tasks"
    patterns = [
        r"does\s+(\w+)\s+have",
        r"(\w+)'s?\s+task",
        r"tasks?\s+for\s+(\w+)",
        r"(\w+)\s+has",
    ]
    import re
    for pattern in patterns:
        match = re.search(pattern, query_lower)
        if match:
            name = match.group(1)
            # Filter out common words
            if name not in ["i", "my", "me", "who", "what", "how", "many", "the", "a", "an"]:
                return name
    return ""

# -----------------------------------------------------------------------------
# INTENT CLASSIFICATION (Enhanced with more intents)
# -----------------------------------------------------------------------------
def classify_intent(query: str) -> str:
    """Enhanced keyword-based intent classification with basic fuzzy matching"""
    query_lower = query.lower()
    
    # 1. Define keyword mapping for intents
    INTENT_KEYWORDS = {
        "help": ["what can you", "help me", "what do you", "capabilities", "how can you", "how to use", "what are your features"],
        "get_profile": ["my profile", "about me", "who am i", "my details", "my info", "profile info", "self info"],
        "get_team_task_summary": ["who has more task", "task comparison", "most task", "team task summary", "workload", "task distribution", "who is busy"],
        "get_person_tasks": ["task", "how many", "assign", "do"], # Requires name check too
        "get_team_members": ["team member", "my team", "colleague", "coworker", "who is in", "team", "tem", "teem", "group members", "my squad", "project member", "members in my project", "how many members", "who are they", "members are there"],
        "get_all_employees": ["all employee", "employee list", "all staff", "everyone", "staff directory", "company list", "who all are in", "organisation", "organization", "members of this company"],
        "get_tasks": ["task", "todo", "to do", "assignment", "pending", "my work", "my task", "taks", "tesk"],
        "get_all_tasks": ["all task", "project task", "every task"],
        "get_attendance": ["attendance", "attendence", "atendance", "clock", "present", "absent", "check in", "check out", "time track", "am i here", "login status", "adendance"],
        "get_leaves": ["leave", "vacation", "time off", "pto", "holiday", "day off", "absent", "leves", "vocation"],
        "get_announcements": ["announcement", "news", "update", "notice", "memo", "anouncement", "what's new"],
        "get_projects": ["project", "my project", "proyect", "projets"],
        "assign_project": ["assign project", "add project to member", "put on project", "give project"],
        "assign_task": ["assign task", "add task", "create task for", "give task"],
        "get_organization_hierarchy": ["hierarchy", "organization", "org chart", "company structure", "organizational", "org structure", "company hierarchy", "hirarchy"],
        "get_overdue_tasks": ["overdue", "late task", "behind schedule", "missed deadline", "locked task"],
        "get_extension_requests": ["extension request", "approve extension", "pending extension", "who wants more time"],
        "greeting": ["hello", "hi", "hey", "good morning", "good afternoon", "good evening", "thanks", "thank you", "greet", "howdy"]
    }

    # 2. Keyword Match with word boundaries for short terms
    import re
    for intent, keywords in INTENT_KEYWORDS.items():
        for kw in keywords:
            # For short keywords (<= 4 chars) or single words, use word boundaries
            if len(kw) <= 4 or " " not in kw:
                pattern = rf"\b{re.escape(kw)}\b"
                if re.search(pattern, query_lower):
                    if intent == "get_person_tasks":
                        if any(k in query_lower for k in ["does ", "has ", " have"]):
                            return intent
                        continue
                    return intent
            else:
                # For phrases, substring match is usually okay
                if kw in query_lower:
                    return intent
            
    # 3. Simple fuzzy match fallback for short queries or missed keywords
    # If no direct match, check for high-probability tokens
    words = query_lower.split()
    for word in words:
        if word in ["tem", "teem"]: return "get_team_members"
        if word in ["taks", "tesk"]: return "get_tasks"
        if word in ["attendence", "atendance"]: return "get_attendance"
        if word in ["leves"]: return "get_leaves"
        
    return "general_chat"

@app.post("/slm/chat")
async def slm_chat(request: SLMQueryRequest):
    """Main SLM chatbot endpoint - DATA GROUNDED (no hallucination)"""
    try:
        query = request.query
        user_id = request.user_id
        user_role = request.user_role or "consultant"
        
        # 1. Classify intent
        intent = classify_intent(query)
        logger.info(f"SLM Intent: '{intent}' for query: '{query}'")
        
        # 2. Fetch user profile to get team_id
        user_profile = {}
        team_id = request.team_id
        if user_id:
            user_profile = await fetch_user_profile(user_id)
            if not team_id:
                team_id = user_profile.get("team_id")
        
        user_name = user_profile.get("full_name", "User")
        
        # 3. Fetch relevant data based on intent
        context_data = ""
        fetched_data = {}
        project_id = request.project_id
        
        if intent == "help":
            context_data = """CAPABILITIES:
I can help you with:
- Team members: "Who are my team members?"
- Your tasks: "Show my tasks", "What are my assignments?"
- Attendance: "Show my attendance", "Clock in/out status"
- Leave requests: "What are my leaves?", "My PTO balance"
- Announcements: "Show recent announcements"
- Projects: "What projects am I on?"
- Profile: "Tell me about myself"
- Comparison: "Who has more tasks?"
"""
        
        elif intent == "get_profile":
            fetched_data["profile"] = user_profile
            if user_profile:
                profile_info = f"""- Name: {user_profile.get('full_name', 'N/A')}
- Email: {user_profile.get('email', 'N/A')}
- Role: {user_profile.get('role', 'N/A')}
- Team ID: {user_profile.get('team_id', 'Not assigned')}"""
                context_data = f"YOUR PROFILE:\n{profile_info}"
            else:
                context_data = "PROFILE DATA: Could not retrieve your profile information."
        
        elif intent == "get_team_members":
            # Pass both team_id and project_id for better lookup
            team_members = await fetch_team_members(team_id=team_id, project_id=project_id)
            fetched_data["team_members"] = team_members
            if team_members:
                members_list = "\n".join([f"- {m.get('full_name', 'Unknown')} ({m.get('role', 'N/A')})" for m in team_members])
                context_data = f"TEAM MEMBERS ({len(team_members)} found):\n{members_list}"
                chat_inventory.add_interaction(user_id, "", "", {"last_entity_type": "team_members"})
            else:
                context_data = "TEAM MEMBERS DATA: I couldn't find any team members for you. This usually means you haven't been assigned to a specific team or project yet. You can ask me 'What projects am I on?' or check with your manager to be assigned to a team."
        
        elif intent == "get_all_employees":
            org_id = user_profile.get("org_id")
            all_employees = await fetch_all_employees(org_id=org_id)
            fetched_data["employees"] = all_employees
            if all_employees:
                emp_list = "\n".join([f"- {e.get('full_name', 'Unknown')} ({e.get('role', 'N/A')})" for e in all_employees])
                msg_suffix = f" in your organization" if org_id else ""
                context_data = f"ALL EMPLOYEES ({len(all_employees)} found{msg_suffix}):\n{emp_list}"
            else:
                context_data = "EMPLOYEES DATA: No employees found in the system for your organization."
        
        elif intent == "get_team_task_summary":
            # Get task count per team member
            task_summary = await fetch_team_task_summary(team_id=team_id, project_id=project_id)
            fetched_data["task_summary"] = task_summary
            chat_inventory.add_interaction(user_id, "", "", {"last_entity_type": "team_task_summary"})
            if task_summary:
                summary_list = "\n".join([f"- {s['name']}: {s['total_tasks']} tasks ({s['completed']} completed, {s['pending']} pending)" for s in task_summary])
                most_tasks = task_summary[0] if task_summary else None
                context_data = f"""TEAM TASK SUMMARY:
{summary_list}

ANALYSIS:
- Person with most tasks: {most_tasks['name']} ({most_tasks['total_tasks']} tasks)"""
            else:
                context_data = "TASK SUMMARY: Could not retrieve task summary for the team."
        
        elif intent == "get_person_tasks":
            # Extract person name from query and fetch their tasks
            person_name = extract_person_name_from_query(query)
            if person_name:
                person = await fetch_person_by_name(person_name)
                if person:
                    person_tasks = await fetch_tasks_for_person(person.get("id"))
                    fetched_data["person"] = person
                    fetched_data["person_tasks"] = person_tasks
                    
                    # Update active context with this person!
                    chat_inventory.add_interaction(user_id, "", "", {
                        "last_entity_type": "person_tasks",
                        "last_person_discussed": person.get("full_name", person_name)
                    })
                    
                    if person_tasks:
                        task_count = len(person_tasks)
                        completed = len([t for t in person_tasks if t.get("status") == "completed"])
                        pending = task_count - completed
                        tasks_list = "\n".join([f"- {t.get('title', 'Untitled')} (Status: {t.get('status', 'N/A')})" for t in person_tasks[:10]])
                        context_data = f"""{person.get('full_name', person_name).upper()}'S TASKS:
Total: {task_count} tasks | Completed: {completed} | Pending: {pending}

Tasks:
{tasks_list}"""
                    else:
                        context_data = f"TASKS DATA: {person.get('full_name', person_name)} has no tasks assigned."
                else:
                    context_data = f"PERSON NOT FOUND: Could not find anyone named '{person_name}' in the system."
            else:
                context_data = "QUERY ERROR: Could not determine which person you're asking about. Please mention their name clearly."
                
        elif intent == "get_tasks":
            tasks = await fetch_user_tasks(user_id)
            fetched_data["tasks"] = tasks
            chat_inventory.add_interaction(user_id, "", "", {"last_entity_type": "my_tasks"})
            if tasks:
                tasks_list = "\n".join([f"- {t.get('title', 'Untitled')} (Status: {t.get('status', 'N/A')}, Due: {t.get('due_date', 'N/A')})" for t in tasks])
                context_data = f"YOUR TASKS ({len(tasks)} found):\n{tasks_list}"
            else:
                context_data = "TASKS DATA: No tasks assigned to you."
        
        elif intent == "get_all_tasks":
            all_tasks = await fetch_all_tasks(project_id)
            fetched_data["all_tasks"] = all_tasks
            if all_tasks:
                tasks_list = "\n".join([f"- {t.get('title', 'Untitled')} (Assigned to: {t.get('assigned_to', 'Unassigned')}, Status: {t.get('status', 'N/A')})" for t in all_tasks])
                context_data = f"ALL TASKS ({len(all_tasks)} found):\n{tasks_list}"
            else:
                context_data = "TASKS DATA: No tasks found in the project."
                
        elif intent == "get_attendance":
            attendance = await fetch_user_attendance(user_id)
            fetched_data["attendance"] = attendance
            if attendance:
                att_list = "\n".join([f"- {a.get('date', 'N/A')}: Clock In: {a.get('clock_in', 'N/A')}, Clock Out: {a.get('clock_out', 'N/A')}" for a in attendance[:5]])
                context_data = f"YOUR ATTENDANCE (Recent {len(attendance[:5])} records):\n{att_list}"
            else:
                context_data = "ATTENDANCE DATA: No attendance records found for you."
                
        elif intent == "get_leaves":
            leaves = await fetch_user_leaves(user_id)
            fetched_data["leaves"] = leaves
            if leaves:
                leaves_list = "\n".join([f"- {l.get('leave_type', 'Leave')} from {l.get('start_date', 'N/A')} to {l.get('end_date', 'N/A')} (Status: {l.get('status', 'N/A')})" for l in leaves])
                context_data = f"YOUR LEAVE RECORDS ({len(leaves)} found):\n{leaves_list}"
            else:
                context_data = "LEAVE DATA: No leave records found for you."
                
        elif intent == "get_announcements":
            announcements = await fetch_announcements(team_id)
            fetched_data["announcements"] = announcements
            if announcements:
                ann_list = "\n".join([f"- {a.get('title', 'Untitled')} ({a.get('event_date', 'N/A')})" for a in announcements[:5]])
                context_data = f"RECENT ANNOUNCEMENTS ({len(announcements[:5])} shown):\n{ann_list}"
            else:
                context_data = "ANNOUNCEMENTS DATA: No recent announcements."
        
        elif intent == "get_projects":
            projects = await fetch_projects(user_id)
            fetched_data["projects"] = projects
            if projects:
                proj_list = "\n".join([f"- {p.get('name', 'Unnamed')} (Status: {p.get('status', 'N/A')})" for p in projects])
                context_data = f"YOUR PROJECTS ({len(projects)} found):\n{proj_list}"
            else:
                context_data = "PROJECTS DATA: No projects found for you."

        elif intent == "get_overdue_tasks":
            # RBAC: Employees see their own, Managers see project/org workload
            if user_role in ["manager", "project_manager", "executive", "admin"]:
                tasks = await fetch_overdue_tasks(project_id=project_id)
                msg_prefix = "OVERDUE TASKS (Project/Team):"
            else:
                tasks = await fetch_overdue_tasks(user_id=user_id)
                msg_prefix = "YOUR OVERDUE TASKS:"
            
            fetched_data["overdue_tasks"] = tasks
            if tasks:
                tasks_list = "\n".join([f"- {t.get('title', 'Untitled')} (Assigned: {t.get('assigned_to', 'N/A')})" for t in tasks])
                context_data = f"{msg_prefix}\n{tasks_list}"
            else:
                context_data = f"OVERDUE TASKS: No overdue tasks found."

        elif intent == "get_extension_requests":
            if user_role in ["manager", "project_manager", "executive", "admin"]:
                org_id = user_profile.get("org_id")
                requests = await fetch_extension_requests(org_id=org_id)
                fetched_data["extension_requests"] = requests
                if requests:
                    req_list = "\n".join([f"- {req.get('profiles', {}).get('full_name', 'Unknown')} requested +{req.get('additional_hours')}h for '{req.get('tasks', {}).get('title', 'N/A')}'" for req in requests])
                    context_data = f"PENDING EXTENSION REQUESTS ({len(requests)} found):\n{req_list}"
                else:
                    context_data = "EXTENSION REQUESTS: No pending extension requests found."
            else:
                context_data = "ACCESS DENIED: Only project managers can view and approve extension requests. Please check your task dashboard for your own request status."

        elif intent == "assign_project":
            if user_role in ["manager", "project_manager", "executive", "admin"]:
                context_data = "INSTRUCTION: To assign a project to a team member, navigate to the workforce management section (e.g. 'Team Members'), find the employee in the list, and click the green 'Project' button. A modal will appear allowing you to select the project and their role."
            else:
                context_data = "INSTRUCTION: You do not have permissions to assign projects. Please contact your manager or an executive if a project assignment is needed."

        elif intent == "assign_task":
            if user_role in ["manager", "project_manager", "executive", "admin"]:
                context_data = "INSTRUCTION: To assign a task, you can use the 'Task' button next to an employee in the workforce list, or navigate to a specific project's task board and use the 'Add Task' button."
            else:
                context_data = "INSTRUCTION: You do not have permissions to assign tasks. Project managers or team leads can assign tasks."
                
        elif intent == "greeting":
            context_data = f"USER INFO: Name is {user_name}, Role is {user_role}. Greet them warmly and offer to help with their work."
        
        elif intent == "get_organization_hierarchy":
            org_id = user_profile.get("org_id")
            if not org_id:
                context_data = f"ERROR: I couldn't find your Organization ID. Please ensure your account is linked to an organization. (User: {user_name})"
            else:
                org_data = await fetch_organization_hierarchy(org_id)
                fetched_data["organization"] = org_data
                if org_data and org_data.get("organization"):
                    org_info = org_data["organization"]
                    roles_breakdown = "\n".join([f"- {role}: {count}" for role, count in org_data.get("roles_breakdown", {}).items()])
                    context_data = f"""ORGANIZATION HIERARCHY:
Organization: {org_info.get('name', 'N/A')}
Total Employees: {org_data.get('employee_count', 0)}

Roles Breakdown:
{roles_breakdown}"""
                else:
                    context_data = "ORGANIZATION DATA: Could not retrieve organization information."
            
        else:
            # General chat - provide basic user context AND active context
            # We access the inventory directly to get the dict
            
            # Let's implement the re-fetching logic here
            ctx = chat_inventory.context_inventory.get(user_id, {})
            last_type = ctx.get("last_entity_type")
            
            context_data = f"USER INFO: Name is {user_name}, Role is {user_role}. Answer their question using conversation memory."
            
            # RE-FETCH DATA based on active context to support "what are those?"
            if last_type == "person_tasks":
                p_name = ctx.get("last_person_discussed")
                if p_name:
                    # Re-fetch person context!
                    person = await fetch_person_by_name(p_name)
                    if person:
                        person_tasks = await fetch_tasks_for_person(person.get("id"))
                        fetched_data["recalled_person_tasks"] = person_tasks
                        
                        task_count = len(person_tasks)
                        completed = len([t for t in person_tasks if t.get("status") == "completed"])
                        pending = task_count - completed
                        tasks_list = "\n".join([f"- {t.get('title', 'Untitled')} (Status: {t.get('status', 'N/A')})" for t in person_tasks[:10]])
                        
                        context_data += f"\n\nACTIVE CONTEXT DATA ({p_name}'s Tasks):\nTotal: {task_count} | Completed: {completed}\nTasks:\n{tasks_list}"
            
            elif last_type == "team_task_summary":
                 # Re-fetch team summary
                 summary = await fetch_team_task_summary(team_id=team_id, project_id=project_id)
                 if summary:
                     s_list = "\n".join([f"- {s['name']}: {s['total_tasks']} tasks" for s in summary])
                     context_data += f"\n\nACTIVE CONTEXT DATA (Team Summary):\n{s_list}"

            # Verify if query is asking for details "what are those", "show me", "details"
            if any(kw in query.lower() for kw in ["what", "show", "detail", "list", "those", "these"]):
                 # If we have re-fetched context data, the LLM will now see it!
                 pass
        
        # 4. Retrieve History and Generate Response
        history = chat_inventory.get_history(user_id)
        
        # Construct messages for LLM
        grounded_system_prompt = f"""You are a helpful workplace assistant for TalentOps.
You MUST respond based SOLELY on the actual data provided below AND the conversation history.
DO NOT make up, invent, or hallucinate any information.

USER CONTEXT:
- Name: {user_name}
- Role: {user_role}

ACTUAL DATABASE DATA:
{context_data if context_data else "No specific data found in database for this query."}

RULES:
1. Use the "ACTUAL DATABASE DATA" to answer the current question. 
2. If "ACTUAL DATABASE DATA" says "No specific data found", inform the user that you couldn't find those records in the system.
3. DO NOT repeat internal headers like "ACTUAL DATABASE DATA" or "USER CONTEXT" in your response.
4. Use "CONVERSATION MEMORY" to understand context (e.g. "what are those?" refers to previous items).
5. Be helpful and concise.
6. Adapt to the user's role ({user_role}).
"""
        
        # Build message chain
        messages = [{"role": "system", "content": grounded_system_prompt}]
        
        # Add history
        for msg in history:
            messages.append(msg)
            
        # Add current user query
        messages.append({"role": "user", "content": query})

        friendly_response = together_client.chat.completions.create(
            model="meta-llama/Meta-Llama-3.1-8B-Instruct-Turbo",
            messages=messages,
            temperature=0.3,
            max_tokens=500
        )
        
        response_text = friendly_response.choices[0].message.content
        
        # 5. Save this interaction to inventory
        chat_inventory.add_interaction(user_id, query, response_text)
        
        return SLMQueryResponse(
            response=response_text,
            action=intent,
            data=fetched_data
        )
        
    except Exception as e:
        logger.error(f"SLM Chat Error: {e}")
        return SLMQueryResponse(
            response=f"I encountered an error processing your request. Please try again.",
            action="error",
            data={"error": str(e)}
        )


@app.get("/slm/tasks")
@app.get("/api/tasks")
async def get_tasks(user_id: Optional[str] = None):
    """Get tasks for a user"""
    try:
        query = supabase.table("tasks").select("*")
        if user_id:
            query = query.eq("assigned_to", user_id)
        result = query.limit(50).execute()
        return {"tasks": result.data, "count": len(result.data)}
    except Exception as e:
        return {"tasks": [], "error": str(e)}

@app.get("/slm/attendance")
@app.get("/api/attendance")
async def get_attendance(user_id: Optional[str] = None, date: Optional[str] = None):
    """Get attendance records"""
    try:
        query = supabase.table("attendance").select("*")
        if user_id:
            query = query.eq("employee_id", user_id)
        if date:
            query = query.eq("date", date)
        result = query.limit(50).execute()
        return {"attendance": result.data, "count": len(result.data)}
    except Exception as e:
        return {"attendance": [], "error": str(e)}

# =============================================================================
# LLM ENDPOINTS (OpenAI with Guardrails)
# =============================================================================
class LLMQueryRequest(BaseModel):
    query: str
    context: Optional[Dict[str, Any]] = None
    temperature: Optional[float] = 0.3
    max_tokens: Optional[int] = 500
    persona: Optional[str] = "hr"

class LLMQueryResponse(BaseModel):
    answer: str
    model: str
    tokens_used: int
    persona: str


# =============================================================================
# USER CONTEXT HELPER
# =============================================================================
async def fetch_user_context(user_id: str) -> Dict[str, Any]:
    """
    Fetches comprehensive user metadata from Supabase:
    - Basic Profile (Name, Role, Email)
    - Active Project (from project_members)
    - Organization (from organization_members)
    """
    context = {
        "user_id": user_id,
        "name": "Unknown User",
        "role": "employee",
        "email": "",
        "project_id": None,
        "project_name": None,
        "org_id": None
    }
    
    try:
        # 1. Fetch Basic Profile from 'profiles' (primary source of truth for TalentOps)
        user_resp = supabase.table("profiles").select("*").eq("id", user_id).limit(1).execute()
        
        # Fallback: If ID lookup fails, and we have a name in context, try fetching by name
        if not user_resp.data and "guest" not in str(user_id).lower():
             logger.warning(f"User ID {user_id} not found in profiles, trying fallback...")
             # This is a bit risky but good for demo/debug
             pass

        if user_resp.data:
            user = user_resp.data[0]
            context["name"] = user.get("full_name") or user.get("name", "User")
            context["role"] = user.get("role", "employee")
            context["email"] = user.get("email", "")
            context["org_id"] = user.get("org_id")
        else:
            # Last ditch effort: if we have a name from frontend, use it
            if "name" in context and context["name"] != "Unknown User":
                logger.info(f"Using provided name '{context['name']}' even if profile missing")
            
        # 2. Fetch Active Project
        # Assuming one active project per user for now
        proj_resp = supabase.table("project_members").select("project_id, projects(name, org_id)").eq("user_id", user_id).limit(1).execute()
        if proj_resp.data:
            membership = proj_resp.data[0]
            context["project_id"] = membership.get("project_id")
            
            # Extract joined project details
            project_details = membership.get("projects")
            if project_details:
                context["project_name"] = project_details.get("name")
                context["org_id"] = project_details.get("org_id") # Often projects are linked to orgs

        # 3. If org_id still missing, check organization_members
        if not context["org_id"]:
             org_resp = supabase.table("organization_members").select("organization_id").eq("user_id", user_id).limit(1).execute()
             if org_resp.data:
                 context["org_id"] = org_resp.data[0].get("organization_id")

        return context
        
    except Exception as e:
        logger.error(f"Error fetching user context for {user_id}: {e}")
        return context

# Load system prompt for LLM
LLM_SYSTEM_PROMPT = """You are a professional workplace assistant for TalentOps HR platform.
You help with HR-related queries, task management, attendance, leaves, and workplace policies.
Stay focused on workplace topics only. Politely decline non-work related queries.

CURRENT USER CONTEXT:
Name: {user_name}
Role: {user_role}
Project: {project_name}
"""

# System prompt for Orchestrator
ORCHESTRATOR_SYSTEM_PROMPT = """You are an intelligent router for the TalentOps ecosystem.
Your job is to analyze the user's query and route it to the correct backend system.

Available Systems:
1. "slm" (Small Language Model / Database): Use this for SPECIFIC DATA queries about the user, their tasks, attendance, leaves, projects, team members, or hierarchy/organization structure.
   - Examples: "Show my tasks", "Am I late?", "Who is in my team?", "Who is in this organization?", "My leave balance", "Assign task to Alice".
2. "rag" (Retrieval Augmented Generation): Use this for GENERAL POLICY documents, handbooks, or "how-to" questions.
   - Examples: "What is the leave policy?", "How to submit expenses?", "Read the vacation rules".
3. "llm" (Large Language Model): Use this for GENERAL CONVERSATION, drafting emails, creative writing, or complex reasoning that doesn't need specific database or document access.
   - Examples: "Write a polite email", "Summarize this text", "What is the capital of France?"

Output strictly a JSON object: {"system": "slm" | "rag" | "llm", "reason": "short explanation"}"""

@app.post("/llm/query")
@app.post("/api/llm/query")
async def llm_query(request: LLMQueryRequest):
    """Query OpenAI LLM with guardrails"""
    try:
        messages = [
            {"role": "system", "content": LLM_SYSTEM_PROMPT},
            {"role": "user", "content": request.query}
        ]
        
        response = openai_client.chat.completions.create(
            model="gpt-4o-mini",
            messages=messages,
            temperature=request.temperature,
            max_tokens=request.max_tokens
        )
        
        return LLMQueryResponse(
            answer=response.choices[0].message.content,
            model="gpt-4o-mini",
            tokens_used=response.usage.total_tokens,
            persona=request.persona or "hr"
        )
    except Exception as e:
        logger.error(f"LLM Query Error: {e}")
        raise HTTPException(status_code=500, detail=str(e))

# =============================================================================
# ORCHESTRATOR (Intelligent Routing)
# =============================================================================
class OrchestratorRequest(BaseModel):
    query: str
    user_id: Optional[Union[str, int]] = None
    project_id: Optional[Union[str, int]] = None
    org_id: Optional[Union[str, int]] = None
    context: Optional[Dict[str, Any]] = None

@app.post("/chat")
@app.post("/orchestrate")
async def orchestrate_query(request: OrchestratorRequest):
    """
    Intelligently routes the query to SLM, RAG, or LLM.
    """
    try:
        # 0. Extract user_id from context if not provided at top level
        user_id = request.user_id
        if not user_id and request.context:
            user_id = request.context.get("user_id")
        
        logger.info(f"Orchestrator received user_id: {user_id}")
        
        # Fetch User Context (Personalization)
        user_context = {}
        if user_id:
            user_context = await fetch_user_context(user_id)
            logger.info(f"Loaded context for user {user_id}: {user_context.get('name')}")
        
        # Merge explicitly provided context
        if request.context:
            user_context.update(request.context)
            
        # Fill in missing IDs from fetching
        project_id = request.project_id
        org_id = request.org_id
        if not project_id and user_context.get("project_id"):
            project_id = user_context.get("project_id")
        if not org_id and user_context.get("org_id"):
            org_id = user_context.get("org_id")

        # 1. Determine Intent using a small, fast LLM call
        
        # Get history to context-aware routing
        history = chat_inventory.get_history(str(user_id), limit=2)
        history_text = ""
        if history:
            history_text = "RECENT CONVERSATION:\n"
            for msg in history:
                history_text += f"{msg['role'].upper()}: {msg['content']}\n"
        
        router_system_prompt_with_history = ORCHESTRATOR_SYSTEM_PROMPT + f"""

{history_text}

INSTRUCTIONS:
- Use the RECENT CONVERSATION above to resolve pronouns (e.g., "what are those", "who is he").
- If the user is asking a follow-up about previously fetched data (tasks, team, profile), route to "slm".
- If the previous response was about specific data, route follow-ups to "slm".
"""

        messages = [
            {"role": "system", "content": router_system_prompt_with_history},
            {"role": "user", "content": request.query}
        ]
        
        router_response = openai_client.chat.completions.create(
            model="gpt-4o-mini",
            messages=messages,
            temperature=0,
            response_format={"type": "json_object"}
        )
        
        routing_decision = json.loads(router_response.choices[0].message.content)
        target_system = routing_decision.get("system", "llm").lower()
        
        logger.info(f"Orchestrator routed '{request.query}' to [{target_system}]")
        
        # 2. Route to the appropriate handler
        if target_system == "slm":
            # Call SLM with full context
            slm_context = user_context.copy()
            slm_req = SLMQueryRequest(
                query=request.query,
                user_id=user_id,  # Use extracted user_id
                project_id=project_id,  # Use extracted project_id
                user_role=user_context.get("role", "employee"),
                context=slm_context
            )
            slm_resp = await slm_chat(slm_req)
            return {
                "system": "slm",
                "response": slm_resp if isinstance(slm_resp, str) else slm_resp.response, 
                "action": slm_resp.action if hasattr(slm_resp, 'action') else None
            }

        elif target_system == "rag":
            # Call RAG with auto-filled IDs
            if not request.org_id:
                 # Try one last ditch effort if we have user_id but fetch failed or returned nothing
                 return {"system": "rag", "response": f"I couldn't find your Organization ID. Please ensure your account is linked to an organization. (User: {user_context.get('name')})"}
                
            rag_req = RAGQueryRequest(
                question=request.query,
                org_id=request.org_id,
                project_id=request.project_id
            )
            rag_resp = await rag_query(rag_req)
            return {
                "system": "rag", 
                "response": rag_resp.get("answer"),
                "sources": rag_resp.get("sources")
            }
            
        else:
            # Call LLM with Personalization
            # format the prompt with user details
            personalized_prompt = LLM_SYSTEM_PROMPT.format(
                user_name=user_context.get("name", "User"),
                user_role=user_context.get("role", "employee"),
                project_name=user_context.get("project_name", "None")
            )
            
            # We need to manually invoke openai here to inject the personalized prompt, 
            # OR update llm_query to accept a system prompt override. 
            # Easier to just call openai directly here or update llm_query.
            # Let's update llm_query's messages construction inside its function? 
            # No, llm_query is separate. Let's make a manual call here for maximum control or pass context.
            
            messages = [
                {"role": "system", "content": personalized_prompt},
                {"role": "user", "content": request.query}
            ]
            
            response = openai_client.chat.completions.create(
                model="gpt-4o-mini",
                messages=messages,
                temperature=0.3,
                max_tokens=500
            )

            return {
                "system": "llm",
                "response": response.choices[0].message.content
            }

    except Exception as e:
        logger.error(f"Orchestrator Error: {e}")
        return {"system": "error", "response": f"I encountered an error trying to process that: {str(e)}"}


# =============================================================================
# RAG ENDPOINTS (Document Ingestion & Query)
# =============================================================================
class RAGIngestRequest(BaseModel):
    doc_id: Optional[str] = None
    org_id: Optional[str] = None
    project_id: Optional[str] = None
    text: Optional[str] = ""
    file_url: Optional[str] = None
    metadata: Dict[str, Any] = {}

class RAGQueryRequest(BaseModel):
    question: str
    org_id: str
    project_id: Optional[str] = None

def chunk_text(text: str, chunk_size=500, overlap=50) -> List[str]:
    """Split text into overlapping chunks"""
    words = text.split()
    if not words:
        return []
    chunks = []
    for i in range(0, len(words), chunk_size - overlap):
        chunk = " ".join(words[i:i + chunk_size])
        chunks.append(chunk)
    return chunks

def get_embeddings(texts: List[str]) -> List[List[float]]:
    """Get embeddings using OpenAI"""
    clean_texts = [t.replace("\n", " ") for t in texts]
    if not clean_texts:
        return []
    try:
        resp = openai_client.embeddings.create(input=clean_texts, model="text-embedding-3-small")
        return [d.embedding for d in resp.data]
    except Exception as e:
        logger.error(f"Embedding Error: {e}")
        return []

@app.post("/rag/ingest")
@app.post("/docs/ingest")
async def rag_ingest(request: RAGIngestRequest):
    """Ingest document for RAG"""
    try:
        doc_id = request.doc_id or request.metadata.get('doc_id')
        org_id = request.org_id or request.metadata.get('org_id')
        project_id = request.project_id or request.metadata.get('project_id')
        
        if not org_id or not doc_id:
            return {"success": False, "message": "Missing org_id or doc_id"}
        
        full_text = request.text or ""
        
        if len(full_text.strip()) < 5:
            return {"success": False, "message": "Text content too short"}
        
        # Chunk and embed
        chunks = chunk_text(full_text)
        embeddings = get_embeddings(chunks)
        
        if not chunks or not embeddings:
            return {"success": False, "message": "Failed to process document"}
        
        # Store in Supabase
        records = []
        for i, chunk in enumerate(chunks):
            records.append({
                "document_id": doc_id,
                "org_id": org_id,
                "project_id": project_id,
                "content": chunk,
                "embedding": embeddings[i]
            })
            
        # Bulk insert
        resp = supabase.table("document_chunks").insert(records).execute()
        
        return {
            "success": True, 
            "chunks": len(chunks), 
            "message": f"Processed and stored {len(chunks)} chunks"
        }
        
    except Exception as e:
        logger.error(f"RAG Ingest Error: {e}")
        return {"success": False, "message": str(e)}

@app.post("/rag/query")
@app.post("/query")
async def rag_query(request: RAGQueryRequest):
    """Query RAG system"""
    try:
        # 1. Get embedding for the question
        q_emb = get_embeddings([request.question])
        if not q_emb:
            return {"answer": "Failed to process question", "sources": []}
        
        query_vector = q_emb[0]
        
        # 2. Search in Supabase (Vector Search)
        params = {
            "query_embedding": query_vector,
            "match_threshold": 0.5, # Adjust as needed
            "match_count": 5,
            "filter": {"org_id": request.org_id, "project_id": request.project_id}
        }
        
        rpc_resp = supabase.rpc("match_documents", params).execute()
        
        context_text = ""
        sources = []
        
        if rpc_resp.data:
            for item in rpc_resp.data:
                context_text += f"---\n{item['content']}\n"
                # If we had document titles, we would add them here. 
                # For now just using ID or part of content
                sources.append(item['id'])
        
        if not context_text:
             context_text = "No relevant documents found in the database."

        # 3. Generate answer using Together AI (Llama 3)
        prompt = f"""You are a helpful assistant. Answer the user's question based ONLY on the following context.
If the context doesn't contain the answer, say "I couldn't find that information in the documents."

CONTEXT:
{context_text}

USER QUESTION:
{request.question}
"""

        response = together_client.chat.completions.create(
            model="meta-llama/Meta-Llama-3.1-8B-Instruct-Turbo",
            messages=[
                {"role": "system", "content": "You are a helpful assistant."},
                {"role": "user", "content": prompt}
            ],
            temperature=0.3
        )
        
        return {
            "answer": response.choices[0].message.content,
            "sources": sources
        }
        
    except Exception as e:
        logger.error(f"RAG Query Error: {e}")
        return {"answer": "Error processing query", "sources": [], "error": str(e)}

# =============================================================================
# SMART BUTTON SUGGESTIONS
# =============================================================================

@app.post("/slm/suggest-buttons")
async def suggest_buttons(request: ButtonSuggestionRequest):
    """Generate smart button suggestions based on context and user behavior"""
    try:
        user_id = request.user_id
        route = request.route
        context = request.context or {}
        role = request.role
        
        # 1. Get static buttons for this route
        static_buttons = get_static_buttons_for_route(route, role)
        
        # 2. Skip dynamic buttons as per user request (only My Tasks and Team Members)
        # dynamic_buttons = get_dynamic_buttons(route, context, role)
        
        # 3. Get AI-generated suggestions (DISABLED)
        # ai_buttons = []
        
        # 4. Return only static buttons (My Tasks and Team Members)
        all_buttons = static_buttons
        categorized = categorize_buttons(all_buttons)
        
        return {"buttons": categorized}
        
    except Exception as e:
        logger.error(f"Error generating button suggestions: {e}")
        return {"buttons": {}}

def get_static_buttons_for_route(route: str, role: str) -> List[Dict]:
    """Get predefined buttons - simplified with role-based extensions"""
    # Core buttons for everyone
    buttons = [
        {"label": "📊 My Tasks", "query": "Show my tasks", "category": "Quick Actions", "priority": 10},
        {"label": "👥 Team Members", "query": "Who are my team members?", "category": "Quick Actions", "priority": 8},
    ]
    
    # Management/Executive specific buttons
    if role in ["manager", "project_manager", "executive", "admin"]:
        buttons.extend([
            {"label": "➕ Assign Project", "query": "How do I assign a project to a team member?", "category": "Management", "priority": 7},
            {"label": "📋 Assign Task", "query": "Assign a task to someone in my team", "category": "Management", "priority": 6},
            {"label": "📈 Team Workload", "query": "Who has more tasks in the team?", "category": "Management", "priority": 5},
            {"label": "⏰ Extensions", "query": "Show me pending extension requests", "category": "Management", "priority": 9},
        ])
    
    return buttons

def get_dynamic_buttons(route: str, context: Dict, role: str) -> List[Dict]:
    """Generate buttons with dynamic page data"""
    buttons = []
    
    if "project" in route.lower() and context.get("project_name"):
        project_name = context["project_name"]
        buttons.append({
            "label": f"📋 {project_name} Tasks",
            "query": f"Show all tasks for {project_name}",
            "category": "Current Project",
            "priority": 10
        })
    
    if context.get("viewing_user_name"):
        user_name = context["viewing_user_name"]
        buttons.append({
            "label": f"👤 {user_name}'s Tasks",
            "query": f"How many tasks does {user_name} have?",
            "category": "Team Member",
            "priority": 8
        })
    
    return buttons

async def generate_ai_button_suggestions(route: str, context: Dict, role: str) -> List[Dict]:
    """Use AI to generate contextual button suggestions"""
    try:
        # Build context for AI
        context_str = f"""Route: {route}
Role: {role}
Context: {json.dumps(context)}

Generate 2 relevant question suggestions for this page.
Return ONLY a JSON array: [{{"label": "📊 Question", "query": "Full question"}}]"""
        
        response = together_client.chat.completions.create(
            model="meta-llama/Meta-Llama-3.1-8B-Instruct-Turbo",
            messages=[
                {"role": "system", "content": "Return ONLY valid JSON array."},
                {"role": "user", "content": context_str}
            ],
            temperature=0.7,
            max_tokens=150
        )
        
        ai_text = response.choices[0].message.content.strip()
        # Extract JSON
        if "[" in ai_text and "]" in ai_text:
            json_start = ai_text.index("[")
            json_end = ai_text.rindex("]") + 1
            ai_text = ai_text[json_start:json_end]
        
        suggestions = json.loads(ai_text)
        
        buttons = []
        for i, sug in enumerate(suggestions[:2]):
            buttons.append({
                "label": sug.get("label", "❓ Ask AI"),
                "query": sug.get("query", ""),
                "category": "AI Suggestions",
                "priority": 6 - i
            })
        
        return buttons
    except Exception as e:
        logger.error(f"AI suggestion error: {e}")
        return []

def categorize_buttons(all_buttons: List[Dict]) -> Dict[str, List[Dict]]:
    """Organize buttons by category"""
    categorized = {}
    for btn in sorted(all_buttons, key=lambda x: x.get("priority", 5), reverse=True):
        category = btn.get("category", "Other")
        if category not in categorized:
            categorized[category] = []
        categorized[category].append({
            "label": btn["label"],
            "query": btn["query"]
        })
    
    # Limit to 5 buttons per category
    for cat in categorized:
        categorized[cat] = categorized[cat][:5]
    
    return categorized

@app.post("/slm/track-button-click")
async def track_button_click(request: ButtonClickTrack):
    """Track button click analytics"""
    try:
        data = {
            "user_id": request.user_id,
            "button_label": request.button_label,
            "button_query": request.button_query,
            "button_category": request.button_category,
            "route": request.route
        }
        supabase.table("chatbot_button_analytics").insert(data).execute()
        return {"status": "tracked"}
    except Exception as e:
        logger.error(f"Error tracking button click: {e}")
        return {"status": "error"}


# =============================================================================
# STARTUP
# =============================================================================
@app.on_event("startup")
async def startup():
    logger.info("=" * 60)
    logger.info("Modal Gateway - Unified Server v2.0")
    logger.info(f"Running on port {PORT}")
    logger.info("=" * 60)
    logger.info("Available endpoints:")
    logger.info("  GET  /              - Root")
    logger.info("  GET  /health        - Health check")
    logger.info("  POST /slm/chat      - SLM Chatbot")
    logger.info("  POST /slm/suggest-buttons - Smart Button Suggestions")
    logger.info("  POST /slm/track-button-click - Button Click Analytics")
    logger.info("  POST /llm/query     - OpenAI LLM")
    logger.info("  POST /rag/query     - RAG Query")
    logger.info("  POST /rag/ingest    - RAG Ingest")
    logger.info("=" * 60)

if __name__ == "__main__":
    print("=" * 60)
    print("Modal Gateway - Unified Server v2.0")
    print(f"Starting on http://0.0.0.0:{PORT}")
    print("=" * 60)
    uvicorn.run(app, host="0.0.0.0", port=PORT)
