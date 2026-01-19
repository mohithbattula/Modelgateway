
import { createClient } from '@supabase/supabase-client';
import dotenv from 'dotenv';
dotenv.config();

const supabase = createClient(process.env.VITE_SUPABASE_URL, process.env.VITE_SUPABASE_ANON_KEY);

async function checkProjects() {
    const { data: projects, error } = await supabase.from('projects').select('id, name');
    if (error) console.error(error);
    else console.log(JSON.stringify(projects, null, 2));

    const { data: members, error: mError } = await supabase.from('project_members').select('project_id');
    if (mError) console.error(mError);
    else {
        const counts = {};
        members.forEach(m => counts[m.project_id] = (counts[m.project_id] || 0) + 1);
        console.log('Member counts:', JSON.stringify(counts, null, 2));
    }
}

checkProjects();
