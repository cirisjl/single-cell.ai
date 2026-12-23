const express = require('express');
const router = express.Router();
const OpenAI = require('openai');
const Anthropic = require('@anthropic-ai/sdk');
const multer = require('multer');
const pdf = require('pdf-parse');
const officeParser = require('officeparser');
// const cheerio = require("cheerio");
const csv = require("csv-parser");
const fs = require('fs');
const { MongoClient } = require('mongodb');
const mongoDBConfig = JSON.parse(fs.readFileSync('./configs/mongoDB.json'));// Import the MongoDB connection configuration
const { mongoUrl, dbName, optionsCollectionName, datasetCollection, userDatasetsCollection, jobsCollection, preProcessResultsCollection, benchmarksCollection, errorlogcollection, projectsCollection, chatHistoryCollection } = mongoDBConfig;

// Configure multer for file uploads (memory storage)
const upload = multer({
    storage: multer.memoryStorage(),
    limits: { fileSize: 10 * 1024 * 1024 } // 10MB limit
});

const toMarkdown = (nodes) => {
    return nodes.map(node => {
        if (node.type === 'heading') return `${'#'.repeat(node.metadata?.level || 1)} ${node.text}`;
        if (node.type === 'list') return `- ${node.text}`;
        if (node.type === 'table') return "[Table Data]"; // expand children for actual table
        return node.text;
    }).join('\n\n');
};

async function sync_chat(userId, role, msg) {
    try {
        if (!msg || msg.length === 0) {
            console.error('No message provided');
            return;
        }
        const client = new MongoClient(mongoUrl);
        await client.connect();
        const db = client.db(dbName);

        // Reference the specific collection
        const collection = db.collection('chat_history');

        // Format the document (Handling our own defaults since Mongoose is gone)
        const newChatSync = {
            userId: userId || 'anonymous',
            // Ensure messages have timestamps if the frontend didn't provide them
            role: role,
            messages: msg,
            timestamp: new Date() // Manual timestamp for when the sync occurred
        };

        // Insert into the database
        const result = await collection.insertOne(newChatSync);
        console.log('Chat history successfully saved to DB!');
    } catch (error) {
        console.error('Error saving chat:', error);
    }
}

const SYSTEM_PROMPT = "You are an expert bioinformatician specializing in single-cell RNA sequencing (scRNA-seq).";
const CHAT_EFFORT = process.env.CHAT_REASONING_EFFORT || 'low';

// One entry per chatbot dropdown option. "Recommend parameters" (api/agent/providers.py)
// reads the same environment variables, so the model a user picks answers both.
// GPT, Gemini and Qwen use the OpenAI SDK (Gemini and Ollama serve OpenAI-compatible
// APIs); Claude uses the Anthropic SDK.
const PROVIDERS = {
    gpt: {
        vendor: 'OpenAI', role: 'ChatGPT', api: 'openai', keyEnv: 'OPENAI_API_KEY',
        model: process.env.OPENAI_MODEL || process.env.AGENT_MODEL || 'gpt-5.6-terra',
        effort: CHAT_EFFORT,
    },
    gemini: {
        vendor: 'Google', role: 'Gemini', api: 'openai', keyEnv: 'GEMINI_API_KEY',
        model: process.env.GEMINI_MODEL || 'gemini-3.8-flash',
        baseURL: process.env.GEMINI_BASE_URL || 'https://generativelanguage.googleapis.com/v1beta/openai/',
        effort: CHAT_EFFORT,
    },
    claude: {
        vendor: 'Anthropic', role: 'Claude', api: 'anthropic', keyEnv: 'ANTHROPIC_API_KEY',
        model: process.env.CLAUDE_MODEL || 'claude-haiku-5-5',
        effort: CHAT_EFFORT,
    },
    // Self-hosted via Ollama, for users who don't want their data sent to an
    // external provider.
    qwen: {
        vendor: 'Ollama', role: 'Qwen', api: 'openai', keyEnv: null, local: true,
        model: process.env.QWEN_MODEL || 'qwen3.5:0.8b',
        baseURL: process.env.OLLAMA_BASE_URL || 'http://host.docker.internal:11434/v1',
        effort: 'none', // skip the thinking phase, slow on CPU
        // The model's Ollama preset is temperature 1 (tuned for thinking mode);
        // a lower value suits non-thinking chat.
        temperature: parseFloat(process.env.QWEN_CHAT_TEMPERATURE || '0.7'),
        timeout: 180 * 1000, // local CPU inference is slow
    },
};

async function chatOpenAICompatible(provider, apiKey, text, imagePart) {
    const client = new OpenAI({
        apiKey: apiKey || 'ollama', // Ollama ignores the key, but the SDK requires one
        baseURL: provider.baseURL,
        ...(provider.timeout && { timeout: provider.timeout, maxRetries: 0 }),
    });
    const content = imagePart
        ? [
            { type: "text", text },
            { type: "image_url", image_url: { url: `data:${imagePart.mimeType};base64,${imagePart.data}` } },
        ]
        : text;
    const messages = [
        { role: "system", content: SYSTEM_PROMPT },
        { role: "user", content },
    ];
    const completion = await client.chat.completions.create({
        model: provider.model,
        messages,
        reasoning_effort: provider.effort,
        ...(provider.temperature !== undefined && { temperature: provider.temperature }),
    });
    const reply = (completion.choices[0].message.content || '').replace(/<think>[\s\S]*?<\/think>/g, '').trim();
    return { messages, reply };
}

async function chatAnthropic(provider, apiKey, text, imagePart) {
    const client = new Anthropic({ apiKey });
    const content = imagePart
        ? [
            { type: "image", source: { type: "base64", media_type: imagePart.mimeType, data: imagePart.data } },
            { type: "text", text },
        ]
        : text;
    const messages = [{ role: "user", content }];
    const response = await client.messages.create({
        model: provider.model,
        max_tokens: 16000,
        system: SYSTEM_PROMPT,
        messages,
        output_config: { effort: provider.effort },
    });
    const reply = response.stop_reason === 'refusal'
        ? 'Sorry, I can\'t help with that request.'
        : response.content.filter(b => b.type === 'text').map(b => b.text).join('').trim();
    return { messages: [{ role: "system", content: SYSTEM_PROMPT }, ...messages], reply };
}

// 429 rate limit, 503 unavailable (e.g. Gemini "high demand"), 529 Anthropic overloaded.
const BUSY_STATUSES = new Set([429, 503, 529]);

function isConnectionError(error) {
    return error instanceof OpenAI.APIConnectionError
        || error instanceof Anthropic.APIConnectionError
        || error.code === 'ECONNREFUSED';
}

router.post('/', upload.single('file'), async (req, res) => {
    let { userId, message, model } = req.body;
    const file = req.file;

    console.log(`[Chat API] User ID: ${userId}`);
    console.log(`[Chat API] Received request for model: ${model}`);

    const provider = PROVIDERS[model];
    if (!provider) {
        return res.status(400).json({ error: 'Invalid model selection' });
    }
    const apiKey = provider.keyEnv ? process.env[provider.keyEnv] : null;
    console.log(`[Chat API] Using ${provider.model}; key present: ${provider.keyEnv ? (apiKey ? 'Yes' : 'No') : 'not needed'}`);
    if (provider.keyEnv && !apiKey) {
        return res.status(503).json({
            error: 'AI Provider Error',
            details: `No API key is configured for ${provider.vendor}. Set ${provider.keyEnv} in .env.`,
        });
    }
    // console.log("message: ", message);
    // console.log("file: ", file ? file.originalname : 'No file attached');

    if (!message && !file) {
        return res.status(400).json({ error: 'Message or file is required' });
    }

    // Default message if only file is provided
    if (!message) {
        message = "Please analyze the attached file.";
    }

    try {
        let fileContext = '';
        let imagePart = null;

        if (file) {
            console.log(`[Chat API] Processing file: ${file.originalname} (${file.mimetype})`);

            if (file.mimetype === 'application/pdf') {
                try {
                    const data = await pdf(file.buffer);
                    fileContext = `\n\n[Attached PDF Content: ${file.originalname}]\n${data.text}\n[End of PDF]\n`;
                } catch (e) {
                    console.error("Error parsing PDF:", e);
                    fileContext = `\n\n[Error reading PDF file: ${file.originalname}]`;
                }
            } else if (file.mimetype === 'application/vnd.openxmlformats-officedocument.wordprocessingml.document' || file.mimetype === 'application/msword' || file.originalname.endsWith('.docx') || file.originalname.endsWith('.pptx') || file.originalname.endsWith('.xlsx') || file.originalname.endsWith('.odt') || file.originalname.endsWith('.odp') || file.originalname.endsWith('.ods') || file.originalname.endsWith('.rtf')) {
                try {
                    const ast = await officeParser.parseOffice(file.buffer, { ocr: true });
                    fileContext = `\n\n[Attached Office File Content: ${file.originalname}]\n${toMarkdown(ast.content)}\n[End of Office File]\n`;
                    console.log("Metadata:", ast.metadata);
                } catch (error) {
                    console.error(error);
                    fileContext = `\n\n[Error reading Office file: ${file.originalname}]`;
                }
            } else if (file.mimetype.startsWith('text/') || file.mimetype === 'application/json' || file.mimetype === 'text/csv' || file.originalname.endsWith('.js') || file.originalname.endsWith('.py') || file.originalname.endsWith('.md')) {
                // Inside your CSV handling block:
                if (file.originalname.endsWith('.csv')) {
                    const jsonCsv = [];
                    const stream = fs.createReadStream(file.buffer) // Use stream if passing file path, but here you have buffer
                        .pipe(csv());

                    // Better approach for Buffer with csv-parser
                    const results = [];
                    // You'd need to convert buffer to stream or use a different parser logic
                    // But keeping your current logic, just slice the array:

                    const fullJson = await new Promise((resolve) => {
                        const rows = [];
                        const bufferStream = new require('stream').PassThrough();
                        bufferStream.end(file.buffer);

                        bufferStream
                            .pipe(csv())
                            .on('data', (data) => rows.push(data))
                            .on('end', () => resolve(rows));
                    });

                    // OPTIMIZATION: Truncate if too large
                    const MAX_ROWS = 50;
                    const truncated = fullJson.slice(0, MAX_ROWS);
                    const isTruncated = fullJson.length > MAX_ROWS;

                    fileContext = `\n\n[Attached CSV Content: ${file.originalname}]\n`;
                    fileContext += `Total Rows: ${fullJson.length} (Showing first ${MAX_ROWS})\n`;
                    fileContext += JSON.stringify(truncated, null, 2);
                    fileContext += `\n[End of CSV Preview]${isTruncated ? '\n(Note: Data truncated for brevity)' : ''}\n`;
                } else {
                    const text = file.buffer.toString('utf8');
                    fileContext = `\n\n[Attached File Content: ${file.originalname}]\n${text}\n[End of File]\n`;
                }
                // const text = file.buffer.toString('utf8');
                // fileContext = `\n\n[Attached File Content: ${file.originalname}]\n${text}\n[End of File]\n`;
            } else if (file.mimetype.startsWith('image/')) {
                // For images, we process them differently based on the model
                const base64Image = file.buffer.toString('base64');
                imagePart = {
                    mimeType: file.mimetype,
                    data: base64Image
                };
            } else {
                fileContext = `\n\n[Attached File: ${file.originalname} (Unsupported type: ${file.mimetype})]`;
            }
        }

        const chat = provider.api === 'anthropic' ? chatAnthropic : chatOpenAICompatible;
        const { messages, reply } = await chat(provider, apiKey, message + fileContext, imagePart);
        await sync_chat(userId, 'user', messages);
        await sync_chat(userId, provider.role, reply);

        res.json({ reply, model: provider.model });

    } catch (error) {
        console.error('Chat API Error:', error);
        if (isConnectionError(error)) {
            const details = provider.local
                ? 'Could not reach the local Qwen model. Check that Ollama is running.'
                : `Could not reach ${provider.vendor}. Please try again.`;
            return res.status(503).json({ error: 'AI Provider Error', details });
        }
        if (error.response) {
            console.error('Chat API Error Response:', error.response.data);
        }

        const status = error.status || 500;
        // Overload and rate limits are temporary. Say so plainly: Gemini returns
        // its error body as a JSON array, which the OpenAI SDK can't read, so its
        // message would otherwise be "503 status code (no body)".
        if (BUSY_STATUSES.has(status)) {
            return res.status(503).json({
                error: 'AI Provider Error',
                details: `${provider.vendor} (${provider.model}) is overloaded or rate-limited right now (HTTP ${status}). Try again in a minute or pick another model.`,
            });
        }
        // Return more specific error message if possible
        const errorMessage = error.message || 'Failed to fetch response from AI provider';
        res.status(status).json({ error: 'AI Provider Error', details: errorMessage });
    }
});

module.exports = router;
