// A Z-Wave JS server whose driver talks to zwave-js's mock controller in this
// process, the way zwave-js's own integration tests wire them: no stick, and no
// serial link whose chunking the mock controller would have to survive.
//
// Inclusion and exclusion are emulated: when the driver starts an inclusion, a
// prepared device joins by itself JOIN_DELAY_MS later; an exclusion removes the
// most recently joined device. JOIN_PROFILE picks the joining device:
//   s2 (default) - requests S2 Authenticated + Unauthenticated, so the driver
//                  asks the application to grant security classes and to
//                  validate the DSK / enter the PIN (logged at startup).
//   insecure     - no security; joins without any user interaction.
import {
  CommandClasses,
  SecurityClass,
  dskToString,
  keyPairFromRawECDHPrivateKey,
} from "@zwave-js/core";
import {
  AddNodeStatus,
  AddNodeToNetworkRequest,
  AddNodeToNetworkRequestStatusReport,
  AddNodeType,
  RemoveNodeFromNetworkRequest,
  RemoveNodeFromNetworkRequestStatusReport,
  RemoveNodeStatus,
  RemoveNodeType,
} from "@zwave-js/serial/serialapi";
import { ZwavejsServer } from "@zwave-js/server";
import { MockController, MockNode } from "@zwave-js/testing";
import { setTimeout as sleep } from "node:timers/promises";
import { Security2CCPublicKeyReport } from "zwave-js";
import {
  createAndStartDriverWithMockPort,
  createDefaultMockControllerBehaviors,
  createDefaultMockNodeBehaviors,
} from "zwave-js/Testing";

const BINARY_SWITCH = 0x25;
const CONFIGURATION = 0x70;
const VERSION = 0x86;

// One mains-powered switch with two configuration parameters.
const NODES = [
  {
    id: 2,
    capabilities: {
      commandClasses: [
        { ccId: BINARY_SWITCH, isSupported: true, version: 1 },
        {
          ccId: CONFIGURATION,
          isSupported: true,
          version: 4,
          parameters: [
            {
              "#": 1,
              valueSize: 1,
              name: "LED brightness",
              minValue: 0,
              maxValue: 10,
              defaultValue: 3,
            },
            {
              "#": 2,
              valueSize: 2,
              name: "Report interval",
              minValue: 30,
              maxValue: 3600,
              defaultValue: 300,
            },
          ],
        },
        { ccId: VERSION, isSupported: true, version: 2 },
      ],
    },
  },
];

const JOIN_DELAY_MS = 2000;
const JOIN_PROFILE = process.env.JOIN_PROFILE ?? "s2";

// Devices that join, modelled on zwave-js's deviceInclusion tests. Capabilities
// are built per join because MockNode keeps the object it is given.
const JOIN_PROFILES = {
  s2: () => ({
    basicDeviceClass: 0x04,
    genericDeviceClass: 0x10,
    specificDeviceClass: 0x01,
    commandClasses: [
      CommandClasses["Z-Wave Plus Info"],
      CommandClasses["Manufacturer Specific"],
      CommandClasses.Version,
      CommandClasses["Security 2"],
      { ccId: BINARY_SWITCH, isSupported: true, version: 1, secure: true },
    ],
    // Authenticated is what makes the driver ask for the DSK/PIN.
    securityClasses: new Set([
      SecurityClass.S2_Authenticated,
      SecurityClass.S2_Unauthenticated,
    ]),
  }),
  insecure: () => ({
    basicDeviceClass: 0x04,
    genericDeviceClass: 0x10,
    specificDeviceClass: 0x01,
    commandClasses: [
      CommandClasses["Z-Wave Plus Info"],
      CommandClasses["Manufacturer Specific"],
      CommandClasses.Version,
      { ccId: BINARY_SWITCH, isSupported: true, version: 1 },
    ],
  }),
};
if (!(JOIN_PROFILE in JOIN_PROFILES)) {
  throw new Error(`JOIN_PROFILE must be one of ${Object.keys(JOIN_PROFILES)}`);
}

// A fixed ECDH key, so the joining S2 device always has the same DSK and PIN.
// The driver shows the DSK minus its first 5 digits; the PIN is those digits.
const s2KeyPair = await keyPairFromRawECDHPrivateKey(Buffer.alloc(32, 0x5a));
const S2_DSK = dskToString(s2KeyPair.publicKey.subarray(0, 16));
const S2_PIN = S2_DSK.slice(0, 5);

// S2 inclusion needs keys; these protect nothing.
const key = (fill) => Buffer.alloc(16, fill);
const securityKeys = {
  S0_Legacy: key(1),
  S2_Unauthenticated: key(2),
  S2_Authenticated: key(3),
  S2_AccessControl: key(4),
};

const { driver, continueStartup, mockPort, serial } =
  await createAndStartDriverWithMockPort({
    securityKeys,
    storage: { cacheDir: "/tmp/zwave-cache" },
    logConfig: { enabled: false },
  });
driver.on("error", (error) => console.error("driver error:", error));

const controller = await MockController.create({
  homeId: 0x7e570001,
  ownNodeId: 1,
  mockPort,
  serial,
  // The mock controller's S2 security manager, which joining nodes copy from.
  securityKeys,
});
controller.defineBehavior(...createDefaultMockControllerBehaviors());
for (const options of NODES) {
  const node = await MockNode.create({ ...options, controller });
  controller.addNode(node);
  node.defineBehavior(...createDefaultMockNodeBehaviors());
}

// MockControllerStateKeys.InclusionState and its values; zwave-js does not
// export them.
const INCLUSION_STATE = "inclusionState";
const ADDING_NODE = 1;
const REMOVING_NODE = 2;

const joinedNodes = [];

// A real S2 device repeats its KEX Set echo until the controller can decrypt
// it, which is only once the user has entered the PIN. zwave-js's mock node
// sends it once, straight away; the E2E test enters the PIN about 17 s later,
// and the driver would then wait for its S2 timeout. Repeat the echo while the
// node is in the network and its bootstrap is still at that step. The mock
// has no handler for KEX Fail, so a failed bootstrap stays at that step too;
// the cap ends the repeats then.
// The S2 mock's bootstrap state key and BootstrapStage.Handshake; zwave-js
// does not export them either.
const S2_BOOTSTRAP_STATE = "Security2_bootstrapState";
const S2_HANDSHAKE = 1;
const repeatKexSetEcho = {
  handleCC(controller, self, cc) {
    if (!(cc instanceof Security2CCPublicKeyReport) || !cc.includingNode) {
      return undefined;
    }
    const defaults = createDefaultMockNodeBehaviors();
    void (async () => {
      for (let attempt = 0; attempt < 60; attempt++) {
        await sleep(2000);
        if (
          controller.nodes.get(self.id) !== self ||
          self.state.get(S2_BOOTSTRAP_STATE)?.stage !== S2_HANDSHAKE
        ) {
          return;
        }
        try {
          for (const behavior of defaults) {
            const response = await behavior.handleCC?.(controller, self, cc);
            if (response) {
              await self.sendResponse(cc, response);
              break;
            }
          }
        } catch (e) {
          console.error("mock: KEX Set repeat:", e);
        }
      }
    })();
    // The default behavior sends the first echo.
    return undefined;
  },
};

async function joinNode(callbackId) {
  if (controller.state.get(INCLUSION_STATE) !== ADDING_NODE) return;
  const id = Math.max(...controller.nodes.keys()) + 1;
  const node = await MockNode.create({
    id,
    controller,
    capabilities: JOIN_PROFILES[JOIN_PROFILE](),
  });
  node.defineBehavior(...createDefaultMockNodeBehaviors());
  node.defineBehavior(repeatKexSetEcho);
  node.ecdhKeyPair = s2KeyPair;

  const report = (status, extra) =>
    controller.sendMessageToHost(
      new AddNodeToNetworkRequestStatusReport({
        callbackId,
        status,
        ...extra,
      }),
    );
  // The same sequence zwave-js's own handleAddNode behavior sends.
  await report(AddNodeStatus.NodeFound);
  await report(AddNodeStatus.AddingSlave, {
    nodeInfo: {
      nodeId: id,
      basicDeviceClass: node.capabilities.basicDeviceClass,
      genericDeviceClass: node.capabilities.genericDeviceClass,
      specificDeviceClass: node.capabilities.specificDeviceClass,
      supportedCCs: [...node.implementedCCs]
        .filter(([, info]) => info.isSupported && info.version > 0)
        .map(([cc]) => cc),
    },
  });
  controller.addNode(node);
  joinedNodes.push(node);
  // The default behavior answers the driver's stop request with Done and this id.
  controller.nodePendingInclusion = { id };
  await report(AddNodeStatus.ProtocolDone);
  console.log(`mock: node ${id} joined (${JOIN_PROFILE})`);
}

async function leaveNode(callbackId) {
  if (controller.state.get(INCLUSION_STATE) !== REMOVING_NODE) return;
  const node = joinedNodes.pop();
  if (!node) return;
  const report = (status, extra) =>
    controller.sendMessageToHost(
      new RemoveNodeFromNetworkRequestStatusReport({
        callbackId,
        status,
        ...extra,
      }),
    );
  await report(RemoveNodeStatus.NodeFound);
  await report(RemoveNodeStatus.RemovingSlave, { nodeId: node.id });
  controller.removeNode(node);
  await report(RemoveNodeStatus.Done);
  console.log(`mock: node ${node.id} left`);
}

// Runs before the default behaviors, which still answer the start request
// with Ready; the device joins (or leaves) a little later.
controller.defineBehavior({
  onHostMessage(controller, msg) {
    const idle = !controller.state.get(INCLUSION_STATE);
    // The driver sends a second, callback-less stop after the add/remove
    // finished; the default behaviors take any request while idle as a start
    // and would leave the controller stuck in "adding" (or "removing").
    if (
      idle &&
      ((msg instanceof AddNodeToNetworkRequest &&
        msg.addNodeType === AddNodeType.Stop) ||
        (msg instanceof RemoveNodeFromNetworkRequest &&
          msg.removeNodeType === RemoveNodeType.Stop))
    ) {
      return true;
    }
    const later = (fn) =>
      setTimeout(
        () => fn(msg.callbackId).catch((e) => console.error("mock:", e)),
        JOIN_DELAY_MS,
      );
    if (
      idle &&
      msg instanceof AddNodeToNetworkRequest &&
      msg.addNodeType === AddNodeType.Any
    ) {
      later(joinNode);
    } else if (
      idle &&
      msg instanceof RemoveNodeFromNetworkRequest &&
      msg.removeNodeType !== RemoveNodeType.Stop
    ) {
      later(leaveNode);
    }
    return undefined;
  },
});

driver.once("driver ready", async () => {
  const server = new ZwavejsServer(driver, {
    port: 3000,
    host: "0.0.0.0",
    enableDNSServiceDiscovery: false,
  });
  await server.start();
  console.log(
    `mock: join profile ${JOIN_PROFILE}` +
      (JOIN_PROFILE === "s2" ? `, S2 DSK ${S2_DSK}, PIN ${S2_PIN}` : ""),
  );
  // tests/src/e2e/utilities/zwave_mock.py waits for this line.
  console.log("zwave mock listening");
});
continueStartup();
