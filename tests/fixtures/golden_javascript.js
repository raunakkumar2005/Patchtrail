import { task } from "./task";
const localTask = require("./local");

export async function runWork(input) {
    return task(input) + localTask(input);
}

export class Worker {
    start() {
        return runWork(this.value);
    }
}
