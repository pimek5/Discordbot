"""DJ Sona's Opus sender and DAVE 0.2 transition handling."""

import asyncio
import logging
import struct

import discord
from discord.enums import SpeakingState
from discord.gateway import DiscordVoiceWebSocket

log = logging.getLogger("DJ Sona.audio")


class SonaGateway(DiscordVoiceWebSocket):
    """Bridge discord.py 2.7.1 voice events to davey 0.2's explicit key changes."""

    async def received_binary_message(self, msg):
        if msg[2] not in (self.MLS_ANNOUNCE_COMMIT_TRANSITION, self.MLS_WELCOME):
            return await super().received_binary_message(msg)

        state = self._connection
        session = state.dave_session
        self.seq_ack, op, transition = struct.unpack_from(">HBH", msg)
        if session is None:
            log.warning("DAVE session missing for op=%s", op)
            return
        try:
            if op == self.MLS_WELCOME:
                session.process_welcome(msg[5:])
            elif not session.process_commit(msg[5:]):
                return
            # Transition 0 takes effect immediately inside prepare_transition.
            session.prepare_transition(transition, state.dave_protocol_version)
        except Exception as exc:
            log.warning("DAVE rejected op=%s error=%s", op, type(exc).__name__)
            await state._recover_from_invalid_commit(transition)
            return
        if transition:
            state.dave_pending_transitions[transition] = state.dave_protocol_version
            await self.send_transition_ready(transition)
        log.info("DAVE prepared op=%s transition=%s ready=%s", op, transition, session.can_encrypt)

    async def received_message(self, msg):
        state = self._connection
        session = state.dave_session
        if session and msg["op"] == self.DAVE_PREPARE_TRANSITION:
            data = msg["d"]
            session.prepare_transition(data["transition_id"], data["protocol_version"])
        elif session and msg["op"] == self.DAVE_EXECUTE_TRANSITION:
            transition = msg["d"]["transition_id"]
            if transition in state.dave_pending_transitions:
                if not session.execute_transition(transition):
                    log.warning("DAVE transition not prepared id=%s", transition)
                    await state._recover_from_invalid_commit(transition)
                    return
                log.info("DAVE executed transition=%s ready=%s", transition, session.can_encrypt)
        await super().received_message(msg)


class OpusSender:
    """One PCM reader per track. Only the event loop touches the live voice session."""

    def __init__(self, client, source, after):
        self.client = client
        self.source = source
        self.after = after
        self.encoder = discord.opus.Encoder(application="audio", signal_type="music", bitrate=128)
        self.active = asyncio.Event()
        self.active.set()
        self.stopped = False
        self.task = asyncio.create_task(self.run())

    def is_playing(self):
        return not self.stopped and self.active.is_set()

    def is_paused(self):
        return not self.stopped and not self.active.is_set()

    def pause(self):
        self.active.clear()

    def resume(self):
        self.active.set()

    def stop(self):
        self.stopped = True
        self.active.set()

    def encode_frame(self):
        frame = self.source.read()
        if not frame:
            return None
        if len(frame) != 3840:
            raise ValueError("Invalid stereo PCM frame size")
        return self.encoder.encode(frame, 960)

    async def end_speech(self):
        if not self.client.is_connected() or self.client._player not in (self, None):
            return
        state = self.client._connection
        if not state.dave_protocol_version or state.can_encrypt:
            for _ in range(5):
                self.client.send_audio_packet(b"\xf8\xff\xfe", encode=False)
        await self.client.ws.speak(SpeakingState.none)

    async def run(self):
        loop = asyncio.get_running_loop()
        speaking = False
        error = None
        try:
            while not self.stopped:
                if not self.active.is_set():
                    if speaking:
                        await self.end_speech()
                        speaking = False
                    await self.active.wait()
                    continue
                packet = await asyncio.to_thread(self.encode_frame)
                if not packet or self.stopped:
                    break
                if not speaking:
                    await self.client.wait_for_audio()
                    if self.stopped:
                        break
                    await self.client.ws.speak(SpeakingState.voice)
                    speaking = True
                    deadline = loop.time()
                await self.client.wait_for_audio()
                if self.stopped:
                    break
                self.client.send_audio_packet(packet, encode=False)
                deadline = max(deadline + 0.020, loop.time())
                await asyncio.sleep(deadline - loop.time())
        except Exception as exc:
            error = exc
        finally:
            self.stopped = True
            try:
                if speaking:
                    await self.end_speech()
            except Exception as exc:
                error = error or exc
            finally:
                if self.client._player is self:
                    self.client._player = None
                if self.after:
                    self.after(error)
                await asyncio.to_thread(self.source.cleanup)
