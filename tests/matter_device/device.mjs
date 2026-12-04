// A virtual Matter on/off light on matter.js, commissionable over IP only (no BLE).
// Modelled on matterjs-server's own integration-test device (packages/matter-server/test/fixtures/TestLightDevice.ts).
// Settings come from the environment so a second instance can run on the same host.
import { Environment, ServerNode } from "@matter/main";
import { OnOffLightDevice } from "@matter/main/devices/on-off-light";
import { VendorId } from "@matter/main/types";

const env = process.env;
const int = (name, fallback) => {
    const value = Number.parseInt(env[name] ?? `${fallback}`, 10);
    if (!Number.isInteger(value)) throw new Error(`${name} is not an integer: ${env[name]}`);
    return value;
};

const port = int("DEVICE_PORT", 5550);
const passcode = int("DEVICE_PASSCODE", 20202021);
const discriminator = int("DEVICE_DISCRIMINATOR", 3840);
const storagePath = env.DEVICE_STORAGE ?? "/data/matter-device";
const name = env.DEVICE_NAME ?? "Virtual Light";
const serial = env.DEVICE_SERIAL ?? `VIRTUAL-${discriminator}`;

Environment.default.vars.set("storage.path", storagePath);

const node = await ServerNode.create({
    id: "device",
    network: { port },
    commissioning: { passcode, discriminator },
    productDescription: { name, deviceType: OnOffLightDevice.deviceType },
    basicInformation: {
        vendorName: "matter.js virtual",
        vendorId: VendorId(0xfff1),
        productName: name,
        nodeLabel: name,
        productId: 0x8000,
        serialNumber: serial,
        uniqueId: `${serial}-uid`,
    },
});

const light = await node.add(OnOffLightDevice, { id: "light" });
light.events.onOff.onOff$Changed.on(value => console.log(`[device] light is now ${value ? "ON" : "OFF"}`));

for (const signal of ["SIGTERM", "SIGINT"]) {
    process.on(signal, () => {
        console.log(`[device] ${signal}, stopping`);
        node.close().then(() => process.exit(0), () => process.exit(1));
    });
}

await node.start();

const { manualPairingCode, qrPairingCode } = node.state.commissioning.pairingCodes;
console.log(`[device] ${name}: port ${port}, discriminator ${discriminator}, passcode ${passcode}, storage ${storagePath}`);
console.log(`[device] commissioned: ${node.lifecycle.isCommissioned}`);
console.log(`[device] manual pairing code: ${manualPairingCode}`);
console.log(`[device] QR code text: ${qrPairingCode}`);
