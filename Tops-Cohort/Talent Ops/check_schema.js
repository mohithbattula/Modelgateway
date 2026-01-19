
const { createClient } = require('@supabase/supabase-client');
require('dotenv').config();

const supabase = createClient(process.env.VITE_SUPABASE_URL, process.env.VITE_SUPABASE_ANON_KEY);

async function checkSchema() {
    const { data: tasks, error: tasksError } = await supabase.from('tasks').select('*').limit(1);
    if (tasksError) console.error('Tasks Error:', tasksError);
    else console.log('Tasks Columns:', tasks && tasks.length > 0 ? Object.keys(tasks[0]) : 'No data');

    const { data: projects, error: projectsError } = await supabase.from('projects').select('*').limit(1);
    if (projectsError) console.error('Projects Error:', projectsError);
    else console.log('Projects Columns:', projects && projects.length > 0 ? Object.keys(projects[0]) : 'No data');
}

checkSchema();
