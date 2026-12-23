#!/usr/bin/env python3
"""
Bootloader Update Tool for Mainboard Firmware
Uses admin CAN channel (0x3f0/0x3f1) to flash bootloader over CAN

The application on the board receives the new bootloader and copies it into
place, so the board must run the application, not the bootloader. Works with
every application that has the update commands.

A board with the STANDALONE image (oams_standalone_*.bin, no bootloader) keeps
its application in the flash that an update erases. The tool asks the board
which image it runs before it sends anything else, and refuses standalone
boards. If the firmware is too old to answer, the operator has to confirm that
the board is not standalone (or pass --yes).

Copyright JR Lomas (C) 2026
This file may be distributed under the terms of the GNU GPLv3 license.
"""
import sys
import os
import socket
import struct
import asyncio
import argparse
import pathlib
from typing import Optional
import zlib

# CAN frame format: <IB3x8s = ID (4 bytes), length (1 byte), padding (3 bytes), data (8 bytes)
CAN_FMT = "<IB3x8s"

# Admin channel IDs
CANBUS_ID_ADMIN = 0x3f0
CANBUS_ID_ADMIN_RESP = 0x3f1

# Admin command codes
ADMIN_CMD_BOOTLOADER_UPDATE_START = 0x20
ADMIN_CMD_BOOTLOADER_UPDATE_CHUNK = 0x21
ADMIN_CMD_BOOTLOADER_UPDATE_VERIFY = 0x22
ADMIN_CMD_BOOTLOADER_UPDATE_COMMIT = 0x23
# There is also ABORT (0x24), which this tool must not send: applications before
# 3.0.0 obey it on every board of the bus and erase their staging area. On an old
# standalone board that is a part of the application. See end_session().

# Which image a board runs. Request: UUID. Response: [variant][version major,
# minor, patch][application offset, high byte][reserved][status, 0 = OK]
ADMIN_CMD_QUERY_VARIANT = 0x30
VARIANT_BOOTLOADER_BASED = 0x00
VARIANT_STANDALONE = 0x01

# Constants
BOOTLOADER_MIN_SIZE = 0x800  # 2KB
BOOTLOADER_MAX_SIZE = 0x2000  # 8KB
FLASH_BASE = 0x08000000
FOOTER_MAGIC = 0x4E434E4B  # see bootloader_src/app_metadata.h
FOOTER_SIZE = 32
# Released bootloaders without a footer: (size, CRC32)
KNOWN_IMAGES = {
    (4760, 0xd95ae2cb): "1.4.0",
    (4764, 0xb7ef454d): "1.4.0",
}
CHUNK_SIZE = 5  # 5 bytes per CAN message
FLASH_PAGE_SIZE = 0x800  # 2KB pages on STM32F072


def output(msg: str) -> None:
    """Print message with flush"""
    sys.stdout.write(msg + "\n")
    sys.stdout.flush()


def crc32(data: bytes) -> int:
    """Calculate CRC32 of data"""
    return zlib.crc32(data) & 0xFFFFFFFF


def check_image(data: bytes) -> str:
    """Return the version of a bootloader image, or raise ValueError.

    Applications before 3.0.0 install whatever they receive. A file that is not
    a complete bootloader would leave the board unable to start.
    """
    if not BOOTLOADER_MIN_SIZE <= len(data) <= BOOTLOADER_MAX_SIZE:
        raise ValueError(
            f"Not a bootloader: {len(data)} bytes, expected "
            f"{BOOTLOADER_MIN_SIZE} to {BOOTLOADER_MAX_SIZE}")
    stack, *vectors = struct.unpack_from("<4I", data)
    if stack % 4 or not 0x20000000 < stack <= 0x20004000 or not all(
            v & 1 and FLASH_BASE <= v < FLASH_BASE + len(data) for v in vectors):
        raise ValueError("Not a bootloader for this board (bad vector table)")

    image = data.rstrip(b"\xff")
    image += b"\xff" * (-len(image) % 4)
    known = KNOWN_IMAGES.get((len(image), crc32(image)))
    if known:
        return known
    body, footer = image[:-FOOTER_SIZE], image[-FOOTER_SIZE:]
    magic, size, body_crc, version = struct.unpack_from("<4I", footer)
    if magic != FOOTER_MAGIC:
        raise ValueError(
            "Incomplete or unknown bootloader file. Only kancan 1.4.0 and newer "
            "can be installed over CAN")
    if (struct.unpack_from("<I", footer, 28)[0] != crc32(footer[:28])
            or size != len(body) or body_crc != crc32(body)):
        raise ValueError("Damaged bootloader file (CRC mismatch)")
    return f"{version >> 16}.{version >> 8 & 0xff}.{version & 0xff}"


def confirm_not_standalone() -> bool:
    """Make the operator say which image the board runs."""
    output(
        "\nWARNING: this tool erases flash at 0x08000000-0x08004000 over CAN.\n"
        "On a board with the STANDALONE image (oams_standalone_*.bin, no\n"
        "bootloader) that is a part of the running application, and the board\n"
        "will not start again until it is flashed over USB (DFU) or SWD.\n"
        "Only continue if the board runs the firmware with a bootloader\n"
        "(oams_*.bin at offset 0x4000, or the combined image).\n")
    try:
        answer = input("Type 'yes' to confirm the target is NOT standalone: ")
    except EOFError:
        return False
    return answer.strip().lower() == "yes"


class BootloaderFlasher:
    def __init__(self, can_interface: str, uuid: str, bootloader_path: pathlib.Path,
                 assume_yes: bool = False):
        self.can_interface = can_interface
        self.uuid = bytes.fromhex(uuid)
        if len(self.uuid) != 6:
            raise ValueError("UUID must be 12 hex characters (6 bytes)")
        self.bootloader_path = bootloader_path
        self.assume_yes = assume_yes
        self.cansock: Optional[socket.socket] = None
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.response_queue: asyncio.Queue = asyncio.Queue()
        # Standalone boards with firmware before 3.0.0 answer every update
        # command on the bus, whichever board it is for, with 0x01.
        self.standalone_boards = 0

    async def _send_admin_command(self, cmd: int, payload: bytes = b"") -> None:
        """Send admin command with UUID targeting"""
        # Admin message format: [CMD (1 byte)] [payload bytes...]
        msg_data = bytes([cmd]) + payload

        # Pad to 8 bytes if needed
        if len(msg_data) < 8:
            msg_data += b'\x00' * (8 - len(msg_data))
        elif len(msg_data) > 8:
            raise ValueError(f"Admin command too long: {len(msg_data)} > 8")

        # Pack CAN frame
        packet = struct.pack(CAN_FMT, CANBUS_ID_ADMIN, len(msg_data), msg_data)
        await self.loop.sock_sendall(self.cansock, packet)

    def _handle_can_response(self) -> None:
        """Handle incoming CAN messages"""
        try:
            data = self.cansock.recv(4096)
        except socket.error:
            return

        if not data:
            return

        # Process all complete frames in buffer
        offset = 0
        while offset + 16 <= len(data):
            packet = data[offset:offset + 16]
            can_id, length, frame_data = struct.unpack(CAN_FMT, packet)
            can_id &= socket.CAN_EFF_MASK

            if can_id == CANBUS_ID_ADMIN_RESP:
                payload = frame_data[:length]
                # Response format: [CMD_ECHO] [data...]
                # We just queue the entire payload
                self.response_queue.put_nowait(payload)

            offset += 16

    async def _wait_response(self, timeout: float, cmd: int, min_length: int) -> bytes:
        """Wait for the response to a command.

        Everything else, such as stale responses and the two-byte answers of
        standalone boards, is discarded.
        """
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise TimeoutError("No response from device")
            try:
                resp = await asyncio.wait_for(self.response_queue.get(), remaining)
            except asyncio.TimeoutError:
                raise TimeoutError("No response from device")
            if len(resp) >= min_length and resp[0] == cmd:
                return resp

    async def query_variant(self) -> Optional[bytes]:
        """Ask the board which image it runs. None if it does not answer."""
        for _ in range(2):  # the first request or its answer may get lost
            await self._send_admin_command(ADMIN_CMD_QUERY_VARIANT, self.uuid)
            try:
                return await self._wait_response(1.0, ADMIN_CMD_QUERY_VARIANT, 8)
            except TimeoutError:
                pass
        return None

    async def check_target_variant(self) -> None:
        """Raise unless the board runs behind a bootloader, or the operator says so."""
        resp = await self.query_variant()
        if resp is not None and resp[7] == 0x00:
            version = f"{resp[2]}.{resp[3]}.{resp[4]}"
            if resp[1] == VARIANT_STANDALONE:
                raise RuntimeError(
                    f"The board runs the STANDALONE firmware v{version}, which has no "
                    "bootloader. An update would overwrite the running application. "
                    "Use USB (DFU) or SWD to change the firmware of this board")
            if resp[1] != VARIANT_BOOTLOADER_BASED:
                raise RuntimeError(f"The board reports an unknown variant: {resp.hex()}")
            output(f"The board runs firmware v{version} behind a bootloader")
            return
        output("The board did not say which image it runs. Either its firmware is too "
               "old, or it cannot be reached.")
        if self.assume_yes:
            output("--yes given: continuing without this check")
        elif not confirm_not_standalone():
            raise RuntimeError("Aborted: not confirmed that the board has a bootloader")

    async def start_update(self, size: int) -> None:
        """Send START command with UUID and size in KB"""
        size_kb = (size + 1023) // 1024  # Round up to KB
        output(f"Starting bootloader update: {size} bytes ({size_kb} KB)")
        # Payload: UUID (6 bytes) + size_kb (1 byte)
        payload = self.uuid + bytes([size_kb])
        await self._send_admin_command(ADMIN_CMD_BOOTLOADER_UPDATE_START, payload)

        # The board answers with eight bytes when it is ready, or with two when it
        # refuses. A standalone board may answer in place of ours, so a refusal
        # is only final if nothing else follows.
        refusals = 0
        try:
            while True:
                resp = await self._wait_response(
                    3.0, ADMIN_CMD_BOOTLOADER_UPDATE_START, 2)
                if len(resp) >= 8:
                    break
                refusals += 1
        except TimeoutError:
            if refusals:
                raise RuntimeError(
                    "The board refused the update. It runs a standalone build, which "
                    "has no bootloader, or its flash cannot be erased")
            raise RuntimeError(
                "No answer to START. Check the UUID, and that the board runs the "
                "application and not the bootloader")
        self.standalone_boards = refusals
        output("Device ready to receive bootloader data")

    async def send_chunk(self, offset: int, data: bytes) -> None:
        """Send a data chunk (5 bytes) with offset"""
        if len(data) > CHUNK_SIZE:
            raise ValueError(f"Chunk too large: {len(data)} > {CHUNK_SIZE}")

        # Pad to 5 bytes if needed
        if len(data) < CHUNK_SIZE:
            data = data + b'\x00' * (CHUNK_SIZE - len(data))

        # Payload: offset (2 bytes, little endian) + data (5 bytes)
        payload = struct.pack("<H", offset) + data
        await self._send_admin_command(ADMIN_CMD_BOOTLOADER_UPDATE_CHUNK, payload)

        # Mainboard firmware 2.x reads one frame per pass of its main loop,
        # which takes a little over 1 ms. With a pause of 1 ms it lost almost
        # half of the chunks and the update stopped.
        await asyncio.sleep(0.002)

    async def verify_bootloader(self, expected_crc: int) -> None:
        """Send VERIFY command with expected CRC32"""
        output(f"Verifying bootloader CRC: 0x{expected_crc:08x}...")
        # Payload: CRC32 (4 bytes, little endian)
        payload = struct.pack("<I", expected_crc)
        await self._send_admin_command(ADMIN_CMD_BOOTLOADER_UPDATE_VERIFY, payload)

        try:
            # Response: [CMD_ECHO] [CRC32 (4 bytes)] [status (1 byte)]
            resp_data = await self._wait_response(
                3.0, ADMIN_CMD_BOOTLOADER_UPDATE_VERIFY, 6)
            device_crc = struct.unpack_from("<I", resp_data, 1)[0]
            if resp_data[5] == 0x01:
                output(f"Bootloader verification successful (device CRC: 0x{device_crc:08x})")
            elif device_crc == expected_crc:
                raise RuntimeError("The board does not accept this file as a bootloader")
            else:
                raise RuntimeError(
                    f"Bootloader verification FAILED on device "
                    f"(expected CRC: 0x{expected_crc:08x}, device CRC: 0x{device_crc:08x})")
        except TimeoutError:
            raise RuntimeError("VERIFY command timed out")

    async def _commit_confirmed(self) -> bool:
        """Wait for the result of one COMMIT."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 10.0  # the copy takes about half a second
        successes = 0
        while True:
            try:
                # Response: [CMD_ECHO] [success (1 byte)]
                resp = await self._wait_response(
                    deadline - loop.time(), ADMIN_CMD_BOOTLOADER_UPDATE_COMMIT, 2)
            except TimeoutError:
                return False
            if resp[1] == 0x01:
                successes += 1
                if successes > self.standalone_boards:
                    return True
            else:
                # Every other board with older firmware refuses at once, while
                # ours is still copying.
                deadline = min(deadline, loop.time() + 3.0)

    async def commit_bootloader(self) -> None:
        """Send COMMIT command to flash bootloader to active area"""
        output("Committing bootloader to flash. Do not switch the board off: a power "
               "loss now can make a recovery over USB (DFU) necessary...")
        for attempt in range(3):
            if attempt:
                output("Not confirmed, repeating COMMIT...")
            await self._send_admin_command(ADMIN_CMD_BOOTLOADER_UPDATE_COMMIT, self.uuid)
            if await self._commit_confirmed():
                output("Bootloader successfully flashed!")
                return
        raise RuntimeError(
            "The board did not confirm the copy. Do NOT switch it off: run this "
            "command again until it succeeds")

    async def transfer(self, bootloader_data: bytes, bl_crc: int) -> None:
        """Send the image to the staging area of the board and verify it there"""
        await self.start_update(len(bootloader_data))

        # Send data in chunks
        total_chunks = (len(bootloader_data) + CHUNK_SIZE - 1) // CHUNK_SIZE
        output(f"Sending {total_chunks} chunks ({len(bootloader_data)} bytes)...")

        next_page_boundary = FLASH_PAGE_SIZE
        for i in range(0, len(bootloader_data), CHUNK_SIZE):
            chunk = bootloader_data[i:i+CHUNK_SIZE]
            await self.send_chunk(i, chunk)

            # Progress indicator
            if i % 500 == 0:
                progress = (i / len(bootloader_data)) * 100
                output(f"Progress: {progress:.1f}% ({i}/{len(bootloader_data)} bytes)")

            # Flow control: wait for page-write ACK when a page
            # boundary is crossed. The firmware ACKs only after
            # completing a flash page write, so we must pause here
            # to avoid overflowing the STM32 CAN RX FIFO while the
            # CPU is stalled programming flash.
            chunk_end = min(i + CHUNK_SIZE, len(bootloader_data))
            if chunk_end >= next_page_boundary:
                try:
                    while True:
                        resp = await self._wait_response(
                            5.0, ADMIN_CMD_BOOTLOADER_UPDATE_CHUNK, 4)
                        if resp[1] == next_page_boundary // FLASH_PAGE_SIZE - 1:
                            break
                except TimeoutError:
                    raise RuntimeError(
                        f"Page write ACK timed out at byte {chunk_end}")
                next_page_boundary += FLASH_PAGE_SIZE

        output(f"All data sent ({len(bootloader_data)} bytes)")

        # Small delay before verify
        await asyncio.sleep(0.5)

        # Verify
        await self.verify_bootloader(bl_crc)

    async def end_session(self, bl_crc: int) -> None:
        """End a session that failed before COMMIT.

        Applications before 3.0.0 would otherwise take part in the next update of
        another board. Every version ends a session when VERIFY fails, and boards
        without a session ignore it.
        """
        await self._send_admin_command(ADMIN_CMD_BOOTLOADER_UPDATE_VERIFY,
                                       struct.pack("<I", bl_crc ^ 0xFFFFFFFF))

    async def flash(self) -> None:
        """Main flashing routine"""
        # Read bootloader binary
        output(f"Reading bootloader from {self.bootloader_path}")
        bootloader_data = self.bootloader_path.read_bytes()

        version = check_image(bootloader_data)
        output(f"Bootloader version {version}")

        # The board counts in whole KB and in chunks of 5 bytes. Older
        # applications include the filler of the last chunk in their CRC, so send
        # full KBs of erased flash.
        bootloader_data += b"\xff" * (-len(bootloader_data) % 1024)

        # Calculate CRC32
        bl_crc = crc32(bootloader_data)

        # Open CAN socket
        output(f"Opening CAN interface: {self.can_interface}")
        self.cansock = socket.socket(socket.PF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
        try:
            self.cansock.bind((self.can_interface,))
        except OSError as e:
            raise RuntimeError(f"Failed to bind to {self.can_interface}: {e}")

        self.cansock.setblocking(False)
        self.loop = asyncio.get_running_loop()
        self.loop.add_reader(self.cansock.fileno(), self._handle_can_response)

        try:
            # Nothing that touches flash may be sent before this check
            await self.check_target_variant()

            try:
                await self.transfer(bootloader_data, bl_crc)
            except BaseException:  # Ctrl-C too
                await self.end_session(bl_crc)
                raise

            # Commit
            await self.commit_bootloader()

        finally:
            if self.loop and self.cansock:
                self.loop.remove_reader(self.cansock.fileno())
            if self.cansock:
                self.cansock.close()


async def main():
    parser = argparse.ArgumentParser(description="Flash bootloader over CAN using admin channel")
    parser.add_argument("-i", "--interface", required=True, help="CAN interface (e.g., can0)")
    parser.add_argument("-u", "--uuid", required=True, help="Target device UUID (12 hex chars)")
    parser.add_argument("-f", "--file", required=True, type=pathlib.Path, help="Bootloader binary file")

    parser.add_argument("-y", "--yes", action="store_true",
                        help="Do not ask when the firmware of the board is too old to "
                             "report its variant. Boards that report STANDALONE are "
                             "always refused")

    args = parser.parse_args()

    if not args.file.exists():
        output(f"Error: Bootloader file not found: {args.file}")
        return 1

    flasher = BootloaderFlasher(args.interface, args.uuid, args.file,
                                assume_yes=args.yes)

    try:
        await flasher.flash()
        output("\nBootloader update completed successfully!")
        return 0
    except Exception as e:
        output(f"\nBootloader update failed: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
