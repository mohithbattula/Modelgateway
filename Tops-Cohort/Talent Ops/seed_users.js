
import { createClient } from '@supabase/supabase-js';
import dotenv from 'dotenv';

dotenv.config();

const supabaseUrl = process.env.VITE_SUPABASE_URL;
const supabaseServiceKey = process.env.SUPABASE_SERVICE_ROLE_KEY;

if (!supabaseUrl || !supabaseServiceKey) {
    console.error('Error: Missing VITE_SUPABASE_URL or SUPABASE_SERVICE_ROLE_KEY in .env');
    console.log('Please add your SUPABASE_SERVICE_ROLE_KEY to the .env file.');
    console.log('You can find it in your Supabase Dashboard -> Project Settings -> API.');
    process.exit(1);
}

const supabase = createClient(supabaseUrl, supabaseServiceKey);

const ORG_ID = 'a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11';
const ORG_NAME = 'Cohort';

const users = [
    { email: 'banubonu@cohort.com', password: 'password123', role: 'executive', name: 'Banu Bonu' },
    { email: 'deepthi@cohort.com', password: 'password123', role: 'manager', name: 'Deepthi' },
    { email: 'abhiram@cohort.com', password: 'password123', role: 'manager', name: 'Abhiram' },
    { email: 'anji@cohort.com', password: 'password123', role: 'manager', name: 'Anji' },
];

// User mentioned managers will add students, so we won't seed them automatically.
// You can add more users to the list above if needed.

async function seedUsers() {
    console.log(`Starting seeding for Organization: ${ORG_NAME}...`);

    for (const user of users) {
        console.log(`Creating user: ${user.email} (${user.role})...`);

        // 1. Create Auth User
        const { data: authData, error: authError } = await supabase.auth.admin.createUser({
            email: user.email,
            password: user.password,
            email_confirm: true,
            user_metadata: { full_name: user.name }
        });

        if (authError) {
            console.error(`  Error creating auth user ${user.email}:`, authError.message);
            // If user already exists, we might still want to update their profile
            continue;
        }

        const userId = authData.user.id;
        console.log(`  User created with ID: ${userId}`);

        // 2. Update Profile
        // The profile might be created automatically via triggers if you have them, 
        // but we will upsert to ensure the correct org_id and role.
        const { error: profileError } = await supabase
            .from('profiles')
            .upsert({
                id: userId,
                email: user.email,
                full_name: user.name,
                role: user.role,
                org_id: ORG_ID
            });

        if (profileError) {
            console.error(`  Error updating profile for ${user.email}:`, profileError.message);
        } else {
            console.log(`  Profile updated successfully.`);
        }
    }

    // Seed Projects
    console.log('Seeding Projects...');
    const { error: projError } = await supabase
        .from('projects')
        .insert([
            { name: 'Q1 Marketing Campaign', description: 'Launch Q1 campaign', status: 'active', org_id: ORG_ID },
            { name: 'Mobile App Dev', description: 'React Native App', status: 'active', org_id: ORG_ID }
        ]);

    if (projError) {
        console.error('Error seeding projects (might already exist):', projError.message);
    } else {
        console.log('Projects seeded.');
    }

    console.log('Seeding complete!');
}

seedUsers();
