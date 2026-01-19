
import asyncio
import json
from unified_server import supabase

async def check_data():
    print('--- PROFILES ---')
    try:
        users = supabase.table('profiles').select('id, full_name, email').execute()
        for u in users.data: 
            print(f"{u.get('full_name')} ({u.get('email')}): {u.get('id')}")
    except Exception as e:
        print(f"Error fetching profiles: {e}")

    print('\n--- TASKS ---')
    try:
        tasks = supabase.table('tasks').select('id, title, assigned_to, status, project_id').execute()
        for t in tasks.data: 
            print(f"{t.get('title')} -> Assigned To: {t.get('assigned_to')} (Status: {t.get('status')})")
    except Exception as e:
        print(f"Error fetching tasks: {e}")

if __name__ == "__main__":
    asyncio.run(check_data())
