import { EmbeddingCache } from './EmbeddingCache';

/**
 * THE embedder for the fleet: google/embeddinggemma-2 at 512 dimensions,
 * served by the Livestack YakGrid gateway. Nothing else (Ollama, TEI, cloud
 * providers, MiniLM) is supported; vectors from different spaces must never be
 * mixed in one store, so model and dimension are fixed here.
 *
 * Request shape (see YAKGRID.md): the `model` field must START with
 * `require:` -- a `yakgrid/` prefix or a bare `class=embed` makes the gateway
 * answer 400 ("N embedding models meet this need").
 */
export const YAKGRID_EMBED_MODEL = 'google/embeddinggemma-2';
export const YAKGRID_EMBED_DIM = 512;
export const YAKGRID_EMBED_REQUIRE = `require:class=embed,model=${YAKGRID_EMBED_MODEL},dim=${YAKGRID_EMBED_DIM}`;
/** Gateway slot is 2048 tokens; longer inputs are refused with HTTP 413. */
export const YAKGRID_EMBED_MAX_CHARS = 1800;
export const YAKGRID_EMBED_BATCH = 16;
const DEFAULT_YAKGRID_URL = 'http://100.64.215.1:8188';
const ATTEMPTS = 3;

export class YakGridEmbeddingError extends Error {
    constructor(message: string) {
        super(message);
        this.name = 'YakGridEmbeddingError';
    }
}

function yakgridUrl(): string {
    return (process.env.YAKGRID_URL || DEFAULT_YAKGRID_URL).replace(/\/+$/, '').replace(/\/v1$/, '');
}

async function postBatch(url: string, input: string[]): Promise<number[][]> {
    let lastError: unknown;
    for (let attempt = 1; attempt <= ATTEMPTS; attempt++) {
        try {
            const response = await fetch(`${url}/v1/embeddings`, {
                method: 'POST',
                headers: { 'content-type': 'application/json', authorization: 'Bearer yakgrid' },
                body: JSON.stringify({ model: YAKGRID_EMBED_REQUIRE, input }),
                signal: AbortSignal.timeout(Number(process.env.YAKGRID_EMBED_TIMEOUT_MS ?? 1_800_000)),
            });
            if (response.status === 503) {
                lastError = new YakGridEmbeddingError(`yakgrid /v1/embeddings returned 503`);
                continue;
            }
            if (!response.ok) {
                const text = await response.text().catch(() => '');
                throw new YakGridEmbeddingError(`yakgrid /v1/embeddings returned ${response.status}: ${text.slice(-500)}`);
            }
            const body = (await response.json()) as {
                model?: string;
                data?: Array<{ embedding?: number[]; index?: number }>;
            };
            if (body.model !== YAKGRID_EMBED_MODEL) {
                throw new YakGridEmbeddingError(`yakgrid served model ${JSON.stringify(body.model)}, expected ${YAKGRID_EMBED_MODEL}`);
            }
            const vectors = [...(body.data ?? [])]
                .sort((a, b) => (a.index ?? 0) - (b.index ?? 0))
                .map((d) => d.embedding ?? []);
            if (vectors.length !== input.length || vectors.some((v) => v.length !== YAKGRID_EMBED_DIM)) {
                throw new YakGridEmbeddingError(
                    `expected ${input.length} vectors of dim ${YAKGRID_EMBED_DIM}, got ${vectors.length} of dims [${vectors.map((v) => v.length).join(',')}]`,
                );
            }
            return vectors;
        } catch (error) {
            // Named errors (4xx, wrong model, wrong shape) are final; socket/timeout errors are retried.
            if (error instanceof YakGridEmbeddingError && !/returned 503/.test(error.message)) throw error;
            lastError = error;
        }
    }
    throw new YakGridEmbeddingError(
        `yakgrid embeddings failed after ${ATTEMPTS} attempts: ${lastError instanceof Error ? lastError.message : String(lastError)}`,
    );
}

/**
 * Embed texts through the YakGrid gateway: one 512-d vector per text, order
 * preserved. Texts are clipped to YAKGRID_EMBED_MAX_CHARS and sent in batches
 * of YAKGRID_EMBED_BATCH. Throws YakGridEmbeddingError on any failure; never
 * returns empty or zero vectors.
 */
export async function embedTexts(texts: string[]): Promise<number[][]> {
    const url = yakgridUrl();
    const out: number[][] = [];
    for (let i = 0; i < texts.length; i += YAKGRID_EMBED_BATCH) {
        const batch = texts.slice(i, i + YAKGRID_EMBED_BATCH).map((t) => t.slice(0, YAKGRID_EMBED_MAX_CHARS));
        out.push(...(await postBatch(url, batch)));
    }
    return out;
}

// Own cache directory: the default `.embedding-cache` may hold vectors of the
// retired embedders (different dimension/space), which must never be read back.
const cache = new EmbeddingCache({
    embeddingFn: async (text) => (await embedTexts([text]))[0],
    cacheDir: '.embedding-cache/embeddinggemma-2-512',
});

/** Cached single-text embedding (YakGrid, embeddinggemma-2, 512-d). */
export async function generateEmbedding(text: string): Promise<number[]> {
    return cache.getEmbedding(text);
}

export function getCosineSimilarity(embedding1: number[], embedding2: number[]): number {
    return cache.getCosineSimilarity(embedding1, embedding2);
}
