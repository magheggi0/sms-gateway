		/* Voce sulla porta seriale (AUDIO_MODE=serial): PCM a 16 bit, ma read() puo' restituire un numero dispari di
		   byte. Prima il byte in piu' si perdeva e da li' in poi ogni campione era disallineato (byte alto e basso
		   scambiati: rumore, voce a scatti, toni DTMF non riconosciuti), anche nelle chiamate dopo. Ora il byte avanzato
		   si rimette davanti alla lettura successiva e a ogni nuova chiamata la porta si svuota e si riparte allineati. */
		{
			static int q_odd = -1;			/* byte avanzato da una lettura dispari, -1 = nessuno */
			static struct ast_channel * q_chan = NULL;	/* chiamata a cui si riferisce l'allineamento */
			char * q_dst = cpvt->a_read_frame.data.ptr;
			int q_pre = 0;
			int q_fd = CPVT_IS_MASTER(cpvt) ? pvt->audio_fd : cpvt->rd_pipe[PIPE_READ];
			if (CPVT_IS_MASTER(cpvt))
			{
				if (q_chan != cpvt->channel)
				{
					q_chan = cpvt->channel;
					q_odd = -1;
					tcflush(q_fd, TCIFLUSH);
				}
				if (q_odd >= 0)
				{
					q_dst[0] = (char) q_odd;
					q_pre = 1;
					q_odd = -1;
				}
			}
			res = read (q_fd, q_dst + q_pre, FRAME_SIZE - q_pre);
			if (res > 0)
				res += q_pre;
			else if (q_pre)
				q_odd = (unsigned char) q_dst[0];
			if (res > 0 && CPVT_IS_MASTER(cpvt) && (res & 1))
			{
				q_odd = (unsigned char) q_dst[res - 1];
				res--;
				if (res == 0)
					errno = EAGAIN;
			}
		}
