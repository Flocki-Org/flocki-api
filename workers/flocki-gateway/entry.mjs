import { WorkerEntrypoint } from "cloudflare:workers";
import gateway, { relaySlack } from "./index.mjs";

export default gateway;

// Bound only by flocki-slack. Not exposed on the public hostname.
export class SlackIngress extends WorkerEntrypoint {
  async fetch(request) {
    return relaySlack(request, this.env);
  }
}
