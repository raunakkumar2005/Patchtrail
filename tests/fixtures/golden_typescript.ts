import type { Task } from "./task";

export interface WorkerOptions {
    retries: number;
}

export type WorkerTask = Task & WorkerOptions;

export function createWorker(options: WorkerOptions): WorkerTask {
    return options as WorkerTask;
}
