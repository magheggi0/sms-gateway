		/* Voce sulla porta seriale (AUDIO_MODE=serial): PCM a 16 bit, ma read() puo' restituire un numero dispari di
		   byte. Prima il byte in piu' si perdeva e da li' in poi ogni campione era disallineato (byte alto e basso
		   scambiati: rumore, voce a scatti, toni DTMF non riconosciuti), anche nelle chiamate dopo. Ora il byte avanzato
		   si rimette davanti alla lettura successiva, a ogni nuova chiamata la porta si svuota e, se il flusso risulta
		   spostato di un byte, si riallinea da solo (si riparte allineati). */
		{
			static int q_odd = -1;			/* byte avanzato da una lettura dispari, -1 = nessuno */
			static struct ast_channel * q_chan = NULL;	/* chiamata a cui si riferisce l'allineamento */
			static int q_bad = 0;			/* blocchi di fila che sembrano disallineati */
			char * q_dst = cpvt->a_read_frame.data.ptr;
			int q_pre = 0;
			int q_fd = CPVT_IS_MASTER(cpvt) ? pvt->audio_fd : cpvt->rd_pipe[PIPE_READ];
			if (CPVT_IS_MASTER(cpvt))
			{
				if (q_chan != cpvt->channel)
				{
					q_chan = cpvt->channel;
					q_odd = -1;
					q_bad = 0;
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
			/* Riallineamento automatico: il flusso della voce non ha confini dei campioni, e uno svuotamento o un byte
			   perso sulla USB lo spostano di un byte. L'audio disallineato ha salti enormi tra un campione e l'altro,
			   quello giusto e' regolare: se per 3 blocchi di fila la lettura spostata di un byte e' nettamente piu'
			   regolare, si salta un byte e si riparte allineati */
			if (res >= 16 && CPVT_IS_MASTER(cpvt))
			{
				const unsigned char * u = (const unsigned char *) q_dst;
				long q_da = 0, q_db = 0;
				int q_i;
				for (q_i = 2; q_i + 1 < res; q_i += 2)
				{
					int a0 = (short) (u[q_i - 2] | (u[q_i - 1] << 8)), a1 = (short) (u[q_i] | (u[q_i + 1] << 8));
					q_da += a1 > a0 ? a1 - a0 : a0 - a1;
				}
				for (q_i = 3; q_i + 1 < res; q_i += 2)
				{
					int b0 = (short) (u[q_i - 2] | (u[q_i - 1] << 8)), b1 = (short) (u[q_i] | (u[q_i + 1] << 8));
					q_db += b1 > b0 ? b1 - b0 : b0 - b1;
				}
				if (q_da > 4 * q_db && q_da / (res / 2) > 200)
					q_bad++;
				else
					q_bad = 0;
				if (q_bad >= 3)
				{
					q_bad = 0;
					ast_debug(1, "[%s] voce seriale riallineata di un byte\n", PVT_ID(pvt));
					if (q_odd >= 0)
						q_odd = -1;			/* si scarta il byte tenuto da parte */
					else
					{
						q_odd = u[res - 1];		/* l'ultimo byte apre il prossimo campione */
						res -= 2;
					}
				}
			}
		}
