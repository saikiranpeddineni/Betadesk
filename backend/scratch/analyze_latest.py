import pandas as pd
import io

data = """Entry Time	Exit Time	Symbol	Side	Qty	Entry	Exit	P&L	R	Strategy	Exit
Jun 18, 09:35 ET	Jun 18, 09:36 ET	MSFT	short	66	377.40	375.54	123.06	0.9	momentum	take_profit
Jun 18, 09:47 ET	Jun 18, 09:48 ET	AAPL	short	84	297.53	297.38	12.68	0.2	rsi2_reversion	RSI(2) normalized to 23
Jun 18, 10:05 ET	Jun 18, 10:10 ET	TSLA	short	64	389.88	391.62	-111.12	-1.1	rsi2_reversion	stop_loss
Jun 18, 10:08 ET	Jun 18, 10:25 ET	NVDA	long	60	208.21	209.64	85.59	1.9	orb	Scaled out 50% at 2R
Jun 18, 10:20 ET	Jun 18, 10:33 ET	MU	long	22	1119.86	1111.43	-185.60	-1.0	orb	stop_loss
Jun 18, 10:52 ET	Jun 18, 11:30 ET	QQQ	long	33	737.97	736.60	-45.04	-1.1	orb	stop_loss
Jun 18, 10:08 ET	Jun 18, 11:37 ET	NVDA	long	60	208.21	208.49	16.60	0.4	orb	Momentum faded (Close < VWAP)
Jun 22, 09:37 ET	Jun 22, 09:41 ET	MU	long	20	1200.98	1191.76	-184.37	-0.8	orb	Momentum faded (Close < VWAP)
Jun 22, 09:40 ET	Jun 22, 09:48 ET	NBIS	long	88	284.31	290.47	542.36	1.4	vwap_reversion	take_profit
Jun 22, 10:01 ET	Jun 22, 10:04 ET	META	long	43	575.04	572.53	-108.34	-1.1	orb	stop_loss
Jun 22, 10:00 ET	Jun 22, 10:07 ET	TSLA	long	30.5	406.05	410.93	148.74	1.9	orb	Scaled out 50% at 2R
Jun 22, 09:52 ET	Jun 22, 10:12 ET	AMD	long	45	555.68	550.61	-228.20	-1.0	orb	stop_loss
Jun 22, 10:04 ET	Jun 22, 10:15 ET	MSFT	long	2	379.18	377.53	-3.30	-1.0	orb	Momentum faded (Close < VWAP)
Jun 22, 10:11 ET	Jun 22, 10:16 ET	QQQ	long	33	745.20	743.73	-48.44	-1.1	orb	stop_loss
Jun 22, 09:41 ET	Jun 22, 10:31 ET	AAPL	long	82	301.29	300.92	-30.37	-0.3	orb	Momentum faded (Close < VWAP)
Jun 22, 10:00 ET	Jun 22, 10:48 ET	TSLA	long	30.5	406.05	405.74	-9.38	-0.1	orb	Momentum faded (Close < VWAP)
Jun 23, 09:32 ET	Jun 23, 09:32 ET	QQQ	short	34	714.08	716.06	-67.52	-0.9	orb	Momentum faded (Close > VWAP)
Jun 23, 09:32 ET	Jun 23, 09:35 ET	MU	short	23	1067.68	1076.62	-205.59	-0.7	news_breakout	Momentum faded (Close > VWAP)
Jun 23, 09:55 ET	Jun 23, 09:59 ET	NBIS	short	88	280.08	283.41	-292.40	-1.0	vwap_reversion	stop_loss
Jun 23, 09:55 ET	Jun 23, 10:01 ET	TSLA	short	64	388.27	389.72	-92.52	-0.6	orb	Momentum faded (Close > VWAP)
Jun 23, 11:08 ET	Jun 23, 11:12 ET	TSLA	short	64	384.38	385.81	-91.14	-1.1	news_breakout	stop_loss
Jun 23, 11:56 ET	Jun 23, 11:56 ET	QQQ	short	34	717.06	717.12	-2.27	-0.1	rsi2_reversion	RSI(2) normalized to 25
Jun 24, 09:32 ET	Jun 24, 09:32 ET	AAPL	short	84	293.18	294.02	-70.34	-1.1	orb	stop_loss
Jun 24, 09:48 ET	Jun 24, 09:48 ET	NVDA	long	123	201.07	200.34	-89.21	-0.7	momentum	EMA9 crossed back below EMA20 -- momentum faded
Jun 24, 09:50 ET	Jun 24, 09:51 ET	TSLA	short	65	381.18	383.63	-158.80	-1.0	momentum	stop_loss
Jun 24, 09:41 ET	Jun 24, 09:51 ET	MU	short	23	1052.00	1058.41	-147.36	-0.5	orb	Momentum faded (Close > VWAP)
Jun 24, 10:56 ET	Jun 24, 12:33 ET	SPY	long	33	738.60	737.42	-38.78	-1.1	orb	stop_loss
Jun 24, 13:06 ET	Jun 24, 13:06 ET	SPY	short	33	736.27	736.20	2.49	0.1	rsi2_reversion	RSI(2) normalized to 25
Jun 25, 09:32 ET	Jun 25, 09:33 ET	META	short	44	553.42	550.59	124.49	0.6	momentum	take_profit
Jun 25, 09:36 ET	Jun 25, 09:38 ET	MU	long	19	1252.23	1237.09	-287.62	-1.0	orb	Momentum faded (Close < VWAP)
Jun 25, 09:44 ET	Jun 25, 09:48 ET	SPY	short	16.5	735.12	732.82	38.06	1.8	orb	Scaled out 50% at 2R
Jun 25, 09:44 ET	Jun 25, 10:06 ET	SPY	short	16.5	735.12	733.89	20.40	1.0	orb	Momentum faded (Close > VWAP)
Jun 25, 09:47 ET	Jun 25, 10:19 ET	MSFT	short	68	357.89	358.94	-71.29	-0.5	orb	Momentum faded (Close > VWAP)
Jun 25, 10:18 ET	Jun 25, 10:20 ET	QQQ	short	34	709.79	712.67	-98.07	-1.1	momentum	stop_loss
Jun 25, 09:54 ET	Jun 25, 12:07 ET	AMD	short	47	517.20	525.01	-367.47	-1.0	orb	stop_loss
Jun 26, 09:32 ET	Jun 26, 09:34 ET	AMD	short	47	511.62	505.65	280.48	0.4	momentum	take_profit
Jun 26, 09:32 ET	Jun 26, 09:40 ET	NVDA	short	127	192.15	192.74	-74.54	-0.2	momentum	Momentum faded (Close > VWAP)
Jun 26, 09:54 ET	Jun 26, 09:57 ET	AAPL	short	89	276.16	276.88	-63.24	-0.7	momentum	EMA9 crossed back above EMA20 -- momentum faded
Jun 26, 09:46 ET	Jun 26, 10:25 ET	MSFT	long	34	361.24	365.56	146.87	2.0	orb	Scaled out 50% at 2R
Jun 26, 10:22 ET	Jun 26, 10:32 ET	NVDA	long	9	194.35	193.42	-8.35	-1.0	orb	stop_loss
Jun 26, 10:02 ET	Jun 26, 10:37 ET	MU	long	20	1182.58	1165.57	-340.29	-0.9	orb	Momentum faded (Close < VWAP)
Jun 26, 09:58 ET	Jun 26, 11:13 ET	QQQ	long	34	708.55	708.88	11.10	0.1	orb	Momentum faded (Close < VWAP)
Jun 26, 09:59 ET	Jun 26, 11:31 ET	SPY	long	16.5	731.30	734.56	53.82	2.0	orb	Scaled out 50% at 2R
Jun 26, 09:59 ET	Jun 26, 14:28 ET	SPY	long	16.5	731.30	732.96	27.51	1.0	orb	Momentum faded (Close < VWAP)
Jun 26, 09:46 ET	Jun 26, 15:55 ET	MSFT	long	34	361.24	375.23	475.92	6.6	orb	end of day
Jun 29, 09:36 ET	Jun 29, 09:39 ET	NVDA	long	126	194.61	193.49	-140.82	-1.0	momentum	stop_loss
Jun 29, 10:04 ET	Jun 29, 10:09 ET	AMD	long	48	512.25	508.04	-202.03	-1.1	vwap_reversion	stop_loss
Jun 29, 09:59 ET	Jun 29, 10:09 ET	QQQ	short	34	713.03	709.56	117.89	1.8	momentum	take_profit
Jun 29, 10:01 ET	Jun 29, 10:09 ET	SPY	short	33	736.80	734.77	67.08	1.7	momentum	take_profit
Jun 29, 09:58 ET	Jun 29, 10:15 ET	MU	short	11.5	1066.67	1036.88	342.58	2.0	orb	Scaled out 50% at 2R
Jun 29, 10:18 ET	Jun 29, 10:23 ET	QQQ	short	35	705.73	708.69	-103.70	-1.1	orb	stop_loss
Jun 29, 10:15 ET	Jun 29, 10:26 ET	SPY	short	33	733.22	734.89	-54.90	-1.1	orb	stop_loss
Jun 29, 09:58 ET	Jun 29, 10:32 ET	MU	short	11.5	1066.67	1061.30	61.75	0.4	orb	Momentum faded (Close > VWAP)
Jun 29, 10:16 ET	Jun 29, 11:53 ET	AAPL	short	87	281.68	282.90	-105.52	-1.1	orb	stop_loss
Jun 30, 09:39 ET	Jun 30, 09:40 ET	QQQ	long	33	729.45	727.56	-62.25	-1.1	orb	stop_loss
Jun 30, 09:56 ET	Jun 30, 10:07 ET	MU	long	21	1147.96	1139.51	-177.40	-0.7	momentum	Momentum faded (Close < VWAP)
Jun 30, 09:53 ET	Jun 30, 10:10 ET	MSFT	long	66	372.21	370.85	-90.00	-0.9	orb	Momentum faded (Close < VWAP)
Jun 30, 10:07 ET	Jun 30, 10:11 ET	TSLA	long	59	415.08	412.69	-141.05	-1.0	orb	stop_loss
Jun 30, 09:53 ET	Jun 30, 10:32 ET	SPY	long	16.5	743.09	744.73	27.10	1.6	orb	Scaled out 50% at 2R
Jun 30, 10:11 ET	Jun 30, 11:00 ET	AAPL	long	43	285.24	286.78	66.25	1.8	orb	Scaled out 50% at 2R
Jun 30, 10:58 ET	Jun 30, 11:05 ET	AMD	long	43	559.46	562.11	113.87	0.6	momentum	take_profit
Jun 30, 10:11 ET	Jun 30, 14:48 ET	AAPL	long	43	285.24	287.06	78.29	2.2	orb	Momentum faded (Close < VWAP)
Jun 30, 09:53 ET	Jun 30, 15:55 ET	SPY	long	16.5	743.09	747.28	69.17	4.0	orb	end of day
Jul 1, 09:33 ET	Jul 1, 09:37 ET	MU	short	22	1079.29	1077.02	50.02	0.2	orb	Momentum faded (Close > VWAP)
Jul 1, 09:42 ET	Jul 1, 09:42 ET	TSLA	short	59	418.53	420.87	-138.23	-1.0	momentum	stop_loss
Jul 1, 09:33 ET	Jul 1, 09:44 ET	META	long	41	599.92	602.37	100.43	0.5	news_breakout	Momentum faded (Close < VWAP)
Jul 1, 09:55 ET	Jul 1, 10:07 ET	SPY	long	32	744.94	746.03	34.91	1.2	momentum	take_profit
Jul 1, 10:13 ET	Jul 1, 10:17 ET	QQQ	long	33	731.13	729.69	-47.26	-1.1	orb	stop_loss
Jul 1, 09:49 ET	Jul 1, 10:29 ET	NBIS	short	101	242.03	238.17	389.76	0.8	vwap_reversion	Reversion achieved (hit VWAP)
Jul 2, 09:37 ET	Jul 2, 09:46 ET	TSLA	short	29	422.73	413.70	261.66	2.2	orb	Scaled out 50% at 2R
Jul 2, 09:45 ET	Jul 2, 10:03 ET	QQQ	long	34	727.43	730.48	103.85	1.8	momentum	take_profit
Jul 2, 09:53 ET	Jul 2, 10:04 ET	AMD	long	46	539.99	547.11	327.61	1.1	momentum	take_profit
Jul 2, 10:04 ET	Jul 2, 10:10 ET	NVDA	long	124	200.00	198.97	-128.32	-1.0	orb	stop_loss
Jul 2, 10:13 ET	Jul 2, 10:23 ET	SPY	long	33	750.71	749.57	-37.62	-1.1	orb	stop_loss
Jul 2, 10:29 ET	Jul 2, 10:50 ET	MU	short	12	1013.11	992.50	247.31	1.9	orb	Scaled out 50% at 2R
Jul 2, 10:47 ET	Jul 2, 11:20 ET	AMD	long	48	518.39	515.18	-154.41	-1.1	vwap_reversion	stop_loss
Jul 2, 10:00 ET	Jul 2, 12:10 ET	META	short	21	591.28	584.94	133.24	1.9	orb	Scaled out 50% at 2R
Jul 2, 09:37 ET	Jul 2, 15:55 ET	TSLA	short	29	422.73	392.24	884.12	7.5	orb	end of day
Jul 2, 10:00 ET	Jul 2, 15:55 ET	META	short	21	591.28	584.94	133.24	1.9	orb	end of day
Jul 2, 10:29 ET	Jul 2, 15:55 ET	MU	short	12	1013.11	964.91	578.33	4.4	orb	end of day
Jul 6, 09:58 ET	Jul 6, 10:07 ET	AMD	short	45	560.42	564.76	-195.30	-1.0	vwap_reversion	stop_loss
Jul 6, 10:01 ET	Jul 6, 10:11 ET	AAPL	long	81	309.65	308.89	-61.45	-0.7	orb	Momentum faded (Close < VWAP)
Jul 6, 10:00 ET	Jul 6, 10:13 ET	META	short	43	584.16	587.37	-137.78	-1.0	orb	stop_loss
Jul 6, 10:47 ET	Jul 6, 10:53 ET	AMD	long	2	570.73	567.15	-7.18	-1.0	news_breakout	stop_loss
Jul 6, 10:46 ET	Jul 6, 10:55 ET	MU	long	24	1017.34	1012.29	-121.34	-1.0	orb	stop_loss
Jul 6, 09:57 ET	Jul 6, 10:56 ET	NVDA	long	128	196.31	195.76	-70.21	-0.6	orb	Momentum faded (Close < VWAP)
Jul 6, 09:52 ET	Jul 6, 11:03 ET	TSLA	long	31	403.01	409.09	188.56	2.1	orb	Scaled out 50% at 2R
Jul 6, 09:52 ET	Jul 6, 11:17 ET	QQQ	long	34	723.55	722.51	-35.67	-0.5	orb	Momentum faded (Close < VWAP)
Jul 6, 09:52 ET	Jul 6, 15:55 ET	TSLA	long	31	403.01	418.20	471.07	5.1	orb	end of day
Jul 7, 09:40 ET	Jul 7, 09:41 ET	QQQ	short	35	711.79	713.68	-66.33	-1.1	orb	stop_loss
Jul 7, 09:47 ET	Jul 7, 09:51 ET	NBIS	short	122	205.72	202.11	440.27	0.9	vwap_reversion	take_profit
Jul 7, 09:55 ET	Jul 7, 10:03 ET	TSLA	short	61	412.73	415.41	-163.83	-1.0	orb	stop_loss
Jul 7, 10:15 ET	Jul 7, 10:16 ET	AAPL	short	81	311.33	312.07	-59.92	-1.0	momentum	EMA9 crossed back above EMA20 -- momentum faded
Jul 7, 10:21 ET	Jul 7, 10:24 ET	MSFT	long	64	395.20	393.50	-108.65	-1.1	orb	stop_loss
Jul 7, 10:05 ET	Jul 7, 10:26 ET	SPY	short	16.5	748.31	746.81	24.68	1.6	orb	Scaled out 50% at 2R
Jul 7, 10:21 ET	Jul 7, 10:37 ET	MU	short	13.5	912.63	895.98	224.68	2.1	orb	Scaled out 50% at 2R
Jul 7, 10:21 ET	Jul 7, 10:59 ET	MU	short	13.5	912.63	916.85	-57.05	-0.5	orb	Momentum faded (Close > VWAP)
Jul 7, 10:12 ET	Jul 7, 11:00 ET	NBIS	short	127	198.95	200.12	-148.56	-0.5	orb	Momentum faded (Close > VWAP)
Jul 7, 10:05 ET	Jul 7, 12:00 ET	SPY	short	16.5	748.31	747.58	12.06	0.8	orb	Momentum faded (Close > VWAP)
Jul 8, 09:35 ET	Jul 8, 09:40 ET	AAPL	short	82	309.35	309.58	-19.17	-0.2	orb	Momentum faded (Close > VWAP)
Jul 8, 09:33 ET	Jul 8, 09:42 ET	MU	long	13.5	929.19	949.69	276.81	2.3	orb	Scaled out 50% at 2R
Jul 8, 09:45 ET	Jul 8, 09:50 ET	NVDA	long	128	198.06	197.69	-47.88	-0.4	orb	Momentum faded (Close < VWAP)
Jul 8, 09:50 ET	Jul 8, 09:50 ET	QQQ	long	35	708.59	707.34	-43.86	-0.8	orb	Momentum faded (Close < VWAP)
Jul 8, 10:01 ET	Jul 8, 10:03 ET	AMD	long	48	519.91	516.81	-149.16	-1.0	orb	stop_loss
Jul 8, 09:33 ET	Jul 8, 10:12 ET	MU	long	13.5	929.19	940.80	156.82	1.3	orb	Momentum faded (Close < VWAP)
Jul 8, 09:54 ET	Jul 8, 10:23 ET	TSLA	short	64	394.52	396.58	-131.72	-0.9	orb	Momentum faded (Close > VWAP)
Jul 9, 09:42 ET	Jul 9, 09:52 ET	NVDA	short	125	201.83	202.59	-95.11	-0.7	orb	Momentum faded (Close > VWAP)
Jul 9, 10:03 ET	Jul 9, 10:07 ET	META	long	42	600.35	595.31	-211.64	-1.1	orb	stop_loss
Jul 9, 10:06 ET	Jul 9, 10:08 ET	QQQ	long	2	722.35	721.26	-2.20	-1.1	orb	stop_loss
Jul 9, 09:53 ET	Jul 9, 10:11 ET	SPY	long	33	748.73	747.50	-40.56	-1.1	orb	stop_loss
Jul 9, 10:01 ET	Jul 9, 10:15 ET	MU	long	24	1028.07	1020.59	-179.40	-0.8	orb	Momentum faded (Close < VWAP)
Jul 9, 09:53 ET	Jul 9, 10:20 ET	AMD	long	45	551.74	550.05	-76.06	-0.3	orb	Momentum faded (Close < VWAP)
Jul 10, 09:32 ET	Jul 10, 09:37 ET	META	long	38	662.91	667.04	156.71	0.9	news_breakout	Momentum faded (Close < VWAP)
Jul 10, 09:42 ET	Jul 10, 09:43 ET	MU	short	26	958.11	966.81	-226.20	-1.0	orb	stop_loss
Jul 10, 10:07 ET	Jul 10, 10:10 ET	TSLA	short	61	408.50	409.96	-89.29	-1.1	momentum	stop_loss
Jul 10, 10:09 ET	Jul 10, 10:10 ET	SPY	long	33	752.87	752.91	1.45	0.1	rsi2_reversion	RSI(2) normalized to 84
Jul 10, 10:04 ET	Jul 10, 10:13 ET	MSFT	short	65	383.72	385.48	-114.00	-1.1	orb	stop_loss
Jul 10, 10:34 ET	Jul 10, 10:50 ET	SPY	short	66	749.44	752.55	-205.29	-0.6	orb	Momentum faded (Close > VWAP)
Jul 10, 09:50 ET	Jul 10, 10:56 ET	NVDA	long	122	205.86	206.04	21.67	0.1	orb	Momentum faded (Close < VWAP)
Jul 13, 09:32 ET	Jul 13, 09:33 ET	MU	short	27	923.02	927.23	-113.67	-0.7	news_breakout	Momentum faded (Close > VWAP)
Jul 13, 09:39 ET	Jul 13, 09:54 ET	NVDA	short	119	208.86	207.17	200.90	0.9	momentum	take_profit
Jul 13, 10:07 ET	Jul 13, 10:14 ET	SPY	short	33	752.36	753.20	-27.76	-0.9	momentum	EMA9 crossed back above EMA20 -- momentum faded
Jul 13, 09:52 ET	Jul 13, 10:17 ET	META	short	37	662.79	656.10	247.43	1.5	momentum	take_profit
Jul 13, 10:12 ET	Jul 13, 10:17 ET	QQQ	long	35	716.09	714.89	-42.04	-1.1	momentum	stop_loss
Jul 13, 10:13 ET	Jul 13, 10:27 ET	TSLA	short	63	394.46	396.07	-101.31	-1.0	orb	Momentum faded (Close > VWAP)
Jul 13, 10:24 ET	Jul 13, 10:33 ET	MSFT	short	65	384.66	386.05	-89.97	-1.1	orb	stop_loss
Jul 14, 09:52 ET	Jul 14, 10:04 ET	META	long	37	662.06	657.86	-155.55	-1.0	orb	stop_loss
Jul 14, 09:55 ET	Jul 14, 10:11 ET	MU	short	12.5	978.20	959.59	232.72	2.0	orb	Scaled out 50% at 2R
Jul 14, 10:08 ET	Jul 14, 10:20 ET	SKHY	short	149	167.53	169.38	-276.75	-1.0	momentum	stop_loss
Jul 14, 09:55 ET	Jul 14, 10:36 ET	MU	short	12.5	978.20	971.11	88.63	0.8	orb	Momentum faded (Close > VWAP)
Jul 14, 10:17 ET	Jul 14, 10:50 ET	MSFT	long	32.5	383.87	386.62	89.24	2.0	orb	Scaled out 50% at 2R
Jul 14, 11:04 ET	Jul 14, 11:09 ET	AAPL	long	79	315.21	315.98	60.59	1.3	momentum	take_profit
Jul 14, 11:07 ET	Jul 14, 11:21 ET	META	long	37	662.11	661.17	-34.95	-0.5	momentum	EMA9 crossed back below EMA20 -- momentum faded
Jul 14, 10:17 ET	Jul 14, 12:02 ET	MSFT	long	32.5	383.87	384.21	11.09	0.3	orb	Momentum faded (Close < VWAP)
Jul 15, 09:32 ET	Jul 15, 09:40 ET	SKHY	short	139	180.11	179.91	28.91	0.1	momentum	Momentum faded (Close > VWAP)
Jul 15, 09:48 ET	Jul 15, 09:49 ET	AAPL	long	78	321.44	320.13	-102.83	-1.1	orb	stop_loss
Jul 15, 09:43 ET	Jul 15, 09:50 ET	QQQ	short	34	721.13	719.68	49.15	1.4	momentum	take_profit
Jul 15, 09:58 ET	Jul 15, 10:04 ET	META	long	38	661.32	664.61	124.94	1.3	momentum	take_profit
Jul 15, 09:46 ET	Jul 15, 10:07 ET	SKHY	short	137	183.18	185.61	-332.05	-1.0	vwap_reversion	stop_loss
Jul 15, 09:43 ET	Jul 15, 10:11 ET	NVDA	short	118	211.67	211.91	-28.28	-0.3	momentum	EMA9 crossed back above EMA20 -- momentum faded
Jul 15, 10:07 ET	Jul 15, 10:34 ET	META	long	18.5	666.15	673.56	136.94	2.3	orb	Scaled out 50% at 2R
Jul 15, 10:07 ET	Jul 15, 12:55 ET	META	long	18.5	666.15	675.37	170.60	2.9	orb	Momentum faded (Close < VWAP)
Jul 16, 09:32 ET	Jul 16, 09:34 ET	META	long	37	678.89	672.48	-237.18	-1.0	rsi2_reversion	stop_loss
Jul 16, 09:33 ET	Jul 16, 09:34 ET	SKHY	short	151	165.21	166.52	-198.01	-0.4	news_breakout	Momentum faded (Close > VWAP)
Jul 16, 09:51 ET	Jul 16, 09:53 ET	SPY	short	33	750.89	752.21	-43.58	-1.1	orb	stop_loss
Jul 16, 09:47 ET	Jul 16, 10:01 ET	MU	short	28	863.95	871.13	-201.24	-0.9	momentum	Momentum faded (Close > VWAP)
Jul 16, 09:44 ET	Jul 16, 10:01 ET	QQQ	short	35	709.01	710.02	-35.48	-0.6	orb	Momentum faded (Close > VWAP)
Jul 16, 10:42 ET	Jul 16, 10:55 ET	NVDA	short	59.5	207.87	206.44	84.91	1.6	orb	Scaled out 50% at 2R
Jul 16, 10:42 ET	Jul 16, 11:40 ET	NVDA	short	59.5	207.87	207.72	8.74	0.2	orb	Momentum faded (Close > VWAP)
Jul 17, 09:32 ET	Jul 17, 09:32 ET	MU	short	30	825.02	832.38	-220.54	-1.0	news_breakout	stop_loss
Jul 17, 09:32 ET	Jul 17, 09:33 ET	NBIS	short	150	166.31	167.14	-125.51	-0.3	momentum	Momentum faded (Close > VWAP)
Jul 17, 09:43 ET	Jul 17, 09:51 ET	QQQ	short	36	687.96	689.66	-61.04	-0.8	orb	Momentum faded (Close > VWAP)
Jul 17, 09:52 ET	Jul 17, 09:57 ET	SKHY	long	163	151.86	154.94	501.97	0.9	momentum	take_profit
Jul 17, 10:32 ET	Jul 17, 10:37 ET	MU	short	28	872.12	878.23	-171.08	-1.0	vwap_reversion	stop_loss
Jul 17, 11:03 ET	Jul 17, 11:09 ET	QQQ	long	36	694.04	694.26	7.82	0.2	rsi2_reversion	RSI(2) normalized to 85
Jul 17, 10:25 ET	Jul 17, 11:47 ET	AMD	short	51	489.88	493.06	-162.01	-1.0	vwap_reversion	stop_loss
Jul 20, 09:52 ET	Jul 20, 10:01 ET	TSLA	short	32.5	379.65	375.68	129.32	2.2	orb	Scaled out 50% at 2R
Jul 20, 09:59 ET	Jul 20, 10:03 ET	MU	short	28	877.32	886.12	-246.20	-1.0	orb	stop_loss
Jul 20, 09:52 ET	Jul 20, 10:13 ET	AAPL	short	37.5	329.73	327.38	88.44	1.9	orb	Scaled out 50% at 2R
Jul 20, 10:14 ET	Jul 20, 10:30 ET	SPY	short	33	744.71	745.71	-32.94	-1.2	orb	stop_loss
Jul 20, 09:59 ET	Jul 20, 10:58 ET	QQQ	short	17.5	701.00	698.64	41.30	1.6	orb	Scaled out 50% at 2R
Jul 20, 10:17 ET	Jul 20, 10:59 ET	MSFT	long	31.5	393.61	396.10	78.50	2.0	orb	Scaled out 50% at 2R
Jul 20, 10:55 ET	Jul 20, 11:02 ET	NVDA	short	122	204.65	205.28	-77.09	-1.1	orb	stop_loss
Jul 20, 09:59 ET	Jul 20, 11:31 ET	QQQ	short	17.5	701.00	701.86	-15.06	-0.6	orb	Momentum faded (Close > VWAP)
Jul 20, 09:52 ET	Jul 20, 12:09 ET	TSLA	short	32.5	379.65	375.30	141.51	2.5	orb	Momentum faded (Close > VWAP)
Jul 20, 09:52 ET	Jul 20, 14:33 ET	AAPL	short	37.5	329.73	326.54	119.76	2.6	orb	Momentum faded (Close > VWAP)
Jul 20, 10:17 ET	Jul 20, 15:55 ET	MSFT	long	31.5	393.61	401.99	264.00	6.8	orb	end of day
Jul 21, 09:32 ET	Jul 21, 09:32 ET	META	short	38	649.71	649.11	22.61	0.1	rsi2_reversion	take_profit
Jul 21, 09:32 ET	Jul 21, 09:47 ET	MU	long	26	929.45	928.88	-14.73	-0.1	news_breakout	Momentum faded (Close < VWAP)
Jul 21, 09:53 ET	Jul 21, 09:56 ET	AMD	long	46	532.41	528.94	-159.27	-1.0	news_breakout	stop_loss
Jul 21, 09:57 ET	Jul 21, 10:00 ET	AAPL	short	77	322.52	324.06	-119.30	-1.0	orb	stop_loss
Jul 21, 09:48 ET	Jul 21, 10:01 ET	QQQ	short	35	703.85	705.72	-65.52	-1.1	orb	stop_loss
Jul 21, 12:09 ET	Jul 21, 12:09 ET	MU	short	25	966.21	969.23	-75.68	-1.1	vwap_reversion	stop_loss
Jul 22, 09:59 ET	Jul 22, 10:05 ET	META	short	39	632.43	635.26	-110.12	-1.1	orb	stop_loss
Jul 22, 09:55 ET	Jul 22, 10:06 ET	MSFT	short	63	391.33	392.79	-91.78	-1.1	orb	stop_loss
Jul 22, 09:54 ET	Jul 22, 10:07 ET	SPY	long	16.5	748.02	749.20	19.40	1.5	orb	Scaled out 50% at 2R
Jul 22, 09:48 ET	Jul 22, 10:07 ET	AMD	long	45	545.11	545.66	24.83	0.1	orb	Momentum faded (Close < VWAP)
Jul 22, 10:02 ET	Jul 22, 10:08 ET	TSLA	long	65	380.05	378.57	-95.66	-1.1	orb	stop_loss
Jul 22, 09:43 ET	Jul 22, 10:10 ET	NVDA	long	120	207.33	206.78	-66.35	-0.6	orb	Momentum faded (Close < VWAP)
Jul 22, 09:54 ET	Jul 22, 10:16 ET	SPY	long	16.5	748.02	747.86	-2.71	-0.2	orb	Momentum faded (Close < VWAP)
Jul 22, 09:56 ET	Jul 22, 10:44 ET	SKHY	long	149	167.07	165.91	-173.82	-0.8	orb	Momentum faded (Close < VWAP)
Jul 23, 09:32 ET	Jul 23, 09:34 ET	TSLA	short	73	336.70	339.28	-188.35	-0.6	news_breakout	Momentum faded (Close > VWAP)
Jul 23, 09:38 ET	Jul 23, 09:39 ET	NVDA	long	117	210.67	209.68	-116.30	-1.0	orb	stop_loss
Jul 23, 09:47 ET	Jul 23, 09:52 ET	SKHY	long	140	176.68	174.09	-362.61	-1.0	orb	stop_loss
Jul 23, 09:48 ET	Jul 23, 09:56 ET	META	long	40	613.60	610.17	-137.39	-1.0	orb	Momentum faded (Close < VWAP)
Jul 23, 10:34 ET	Jul 23, 10:50 ET	TSLA	long	75	323.80	322.30	-112.81	-1.0	vwap_reversion	stop_loss
Jul 23, 11:21 ET	Jul 23, 11:22 ET	TSLA	long	76	321.86	320.79	-81.59	-1.1	vwap_reversion	stop_loss
Jul 24, 09:51 ET	Jul 24, 09:51 ET	NVDA	long	117	208.35	207.16	-139.59	-1.0	momentum	stop_loss
Jul 24, 09:42 ET	Jul 24, 09:54 ET	QQQ	short	17.5	689.18	686.45	47.86	1.6	orb	Scaled out 50% at 2R
Jul 24, 09:56 ET	Jul 24, 09:58 ET	META	short	40	601.82	604.06	-89.65	-1.1	orb	stop_loss
Jul 24, 10:13 ET	Jul 24, 10:22 ET	MSFT	short	64	381.50	383.03	-97.47	-1.1	orb	stop_loss
Jul 24, 09:48 ET	Jul 24, 10:23 ET	AAPL	long	37.5	326.49	328.75	84.90	1.9	orb	Scaled out 50% at 2R
Jul 24, 09:54 ET	Jul 24, 10:38 ET	TSLA	short	39	315.14	310.48	181.54	2.0	orb	Scaled out 50% at 2R
Jul 24, 09:42 ET	Jul 24, 10:58 ET	QQQ	short	17.5	689.18	687.61	27.56	0.9	orb	Momentum faded (Close > VWAP)
Jul 24, 09:48 ET	Jul 24, 11:01 ET	AMD	short	46	529.89	530.11	-9.75	-0.0	orb	Momentum faded (Close > VWAP)
Jul 24, 09:48 ET	Jul 24, 15:55 ET	AAPL	long	37.5	326.49	333.21	252.30	5.7	orb	end of day
Jul 24, 09:54 ET	Jul 24, 15:55 ET	TSLA	short	39	315.14	311.58	138.63	1.5	orb	end of day
Jul 27, 09:37 ET	Jul 27, 09:41 ET	TSLA	long	78	314.51	313.48	-80.78	-0.6	momentum	Momentum faded (Close < VWAP)
Jul 27, 09:49 ET	Jul 27, 09:50 ET	NVDA	short	122	201.27	202.59	-161.14	-1.0	orb	stop_loss
Jul 27, 10:06 ET	Jul 27, 10:07 ET	SKHY	long	165	148.93	147.65	-211.91	-1.0	vwap_reversion	stop_loss
Jul 27, 10:00 ET	Jul 27, 10:13 ET	MU	short	13.5	906.70	884.11	304.99	2.2	orb	Scaled out 50% at 2R
Jul 27, 10:02 ET	Jul 27, 10:15 ET	AMD	short	24	504.08	496.91	172.20	1.4	orb	Scaled out 50% at 2R
Jul 27, 10:05 ET	Jul 27, 10:27 ET	QQQ	short	18	684.35	681.66	48.54	1.5	orb	Scaled out 50% at 2R
Jul 27, 10:03 ET	Jul 27, 10:29 ET	SPY	short	16.5	741.20	739.43	29.27	1.5	orb	Scaled out 50% at 2R
Jul 27, 10:00 ET	Jul 27, 12:26 ET	MU	short	13.5	906.70	886.26	275.96	2.0	orb	Momentum faded (Close > VWAP)
Jul 27, 10:05 ET	Jul 27, 14:56 ET	QQQ	short	18	684.35	682.01	42.24	1.3	orb	Momentum faded (Close > VWAP)
Jul 27, 10:03 ET	Jul 27, 14:56 ET	SPY	short	16.5	741.20	739.27	31.91	1.6	orb	Momentum faded (Close > VWAP)
Jul 27, 10:02 ET	Jul 27, 15:02 ET	AMD	short	24	504.08	489.64	346.71	2.8	orb	Momentum faded (Close > VWAP)
Jul 28, 09:34 ET	Jul 28, 09:45 ET	MU	short	14.5	832.04	817.19	215.33	1.6	orb	Scaled out 50% at 2R
Jul 28, 09:42 ET	Jul 28, 09:49 ET	QQQ	short	18.5	673.19	669.69	64.59	2.3	orb	Scaled out 50% at 2R
Jul 28, 09:46 ET	Jul 28, 09:51 ET	SPY	short	33	736.93	738.12	-39.11	-1.1	orb	stop_loss
Jul 28, 09:42 ET	Jul 28, 10:04 ET	AAPL	short	73	338.75	336.61	156.38	1.7	momentum	take_profit
Jul 28, 09:42 ET	Jul 28, 10:07 ET	QQQ	short	18.5	673.19	672.23	17.68	0.6	orb	Momentum faded (Close > VWAP)
Jul 28, 10:17 ET	Jul 28, 10:19 ET	NBIS	long	152	164.79	162.57	-338.28	-1.0	vwap_reversion	stop_loss
Jul 28, 10:12 ET	Jul 28, 10:21 ET	AMD	short	27.5	453.16	444.04	250.82	2.1	orb	Scaled out 50% at 2R
Jul 28, 09:54 ET	Jul 28, 10:38 ET	SKHY	long	192	129.93	131.18	240.54	0.7	vwap_reversion	Reversion achieved (hit VWAP)
Jul 28, 09:34 ET	Jul 28, 10:42 ET	MU	short	14.5	832.04	811.79	293.72	2.2	orb	Momentum faded (Close > VWAP)
Jul 28, 10:12 ET	Jul 28, 10:49 ET	AMD	short	27.5	453.16	453.19	-0.86	-0.0	orb	Momentum faded (Close > VWAP)
Jul 28, 09:53 ET	Jul 28, 11:05 ET	META	short	21	593.70	588.12	117.15	2.3	orb	Scaled out 50% at 2R
Jul 28, 09:53 ET	Jul 28, 11:17 ET	META	short	21	593.70	593.33	7.82	0.1	orb	Momentum faded (Close > VWAP)
Jul 29, 09:32 ET	Jul 29, 09:32 ET	AAPL	long	146	341.80	340.73	-156.44	-0.3	orb	Momentum faded (Close < VWAP)
Jul 29, 09:33 ET	Jul 29, 09:34 ET	MSFT	short	64	389.90	391.19	-82.32	-1.1	orb	stop_loss
Jul 29, 09:41 ET	Jul 29, 09:47 ET	NBIS	long	154	161.43	159.52	-294.02	-1.0	vwap_reversion	stop_loss
Jul 29, 10:20 ET	Jul 29, 10:25 ET	MU	long	31	800.60	794.01	-204.26	-1.0	vwap_reversion	stop_loss
Jul 29, 11:01 ET	Jul 29, 11:09 ET	META	short	42	588.80	590.06	-53.16	-1.1	momentum	stop_loss
Jul 29, 11:54 ET	Jul 29, 11:54 ET	MU	long	31	778.21	775.01	-98.91	-1.1	vwap_reversion	stop_loss
Jul 30, 09:35 ET	Jul 30, 09:40 ET	MU	long	15.5	792.30	809.59	267.99	2.0	orb	Scaled out 50% at 2R
Jul 30, 09:40 ET	Jul 30, 09:53 ET	AAPL	short	75	331.75	333.03	-95.85	-0.8	orb	Momentum faded (Close > VWAP)
Jul 30, 09:45 ET	Jul 30, 09:57 ET	NBIS	long	68.5	182.79	191.96	628.15	1.8	orb	Scaled out 50% at 2R
Jul 30, 09:45 ET	Jul 30, 09:57 ET	QQQ	long	18.5	677.20	680.77	66.20	1.6	orb	Scaled out 50% at 2R
Jul 30, 09:59 ET	Jul 30, 10:01 ET	AMD	short	53	478.67	482.14	-183.50	-1.0	vwap_reversion	stop_loss
Jul 30, 09:34 ET	Jul 30, 10:06 ET	MSFT	long	56	442.88	445.49	146.01	0.5	orb	Momentum faded (Close < VWAP)
Jul 30, 09:47 ET	Jul 30, 10:48 ET	SPY	long	34	737.04	737.20	5.61	0.1	orb	Momentum faded (Close < VWAP)
Jul 30, 09:45 ET	Jul 30, 10:57 ET	QQQ	long	18.5	677.20	678.49	23.94	0.6	orb	Momentum faded (Close < VWAP)
Jul 30, 09:45 ET	Jul 30, 12:35 ET	NBIS	long	68.5	182.79	187.62	330.92	0.9	orb	Momentum faded (Close < VWAP)
Jul 30, 09:35 ET	Jul 30, 15:55 ET	MU	long	15.5	792.30	875.17	1284.59	9.7	orb	end of day
Jul 31, 09:35 ET	Jul 31, 09:35 ET	MU	long	27	928.33	918.78	-257.70	-0.9	orb	Momentum faded (Close < VWAP)
Jul 31, 09:32 ET	Jul 31, 09:43 ET	AAPL	short	83	303.95	302.51	119.41	0.8	news_breakout	Momentum faded (Close > VWAP)
Jul 31, 09:47 ET	Jul 31, 09:49 ET	SKHY	long	167	152.07	149.81	-377.49	-1.0	vwap_reversion	stop_loss
Jul 31, 09:51 ET	Jul 31, 10:03 ET	AMD	long	51	495.23	490.66	-232.93	-1.0	vwap_reversion	stop_loss
Jul 31, 10:02 ET	Jul 31, 10:05 ET	MSFT	long	55	461.64	458.83	-154.78	-1.0	orb	stop_loss
Jul 31, 09:46 ET	Jul 31, 10:06 ET	SPY	short	17	743.07	740.38	45.79	2.3	orb	Scaled out 50% at 2R
Jul 31, 09:48 ET	Jul 31, 10:14 ET	TSLA	short	41	307.33	302.87	182.77	2.4	orb	Scaled out 50% at 2R
Jul 31, 09:46 ET	Jul 31, 10:41 ET	SPY	short	17	743.07	741.66	24.02	1.2	orb	Momentum faded (Close > VWAP)
Jul 31, 09:48 ET	Jul 31, 10:46 ET	TSLA	short	41	307.33	307.08	10.13	0.1	orb	Momentum faded (Close > VWAP)
Aug 3, 09:32 ET	Aug 3, 09:36 ET	MU	short	32	775.17	782.95	-248.69	-0.9	news_breakout	Momentum faded (Close > VWAP)
Aug 3, 09:34 ET	Aug 3, 09:38 ET	TSLA	long	40	313.14	315.76	104.57	1.9	orb	Scaled out 50% at 2R
Aug 3, 09:36 ET	Aug 3, 09:43 ET	META	long	22	572.70	580.41	169.72	1.6	orb	Scaled out 50% at 2R
Aug 3, 09:34 ET	Aug 3, 09:47 ET	TSLA	long	40	313.14	315.39	89.77	1.6	orb	Momentum faded (Close < VWAP)
Aug 3, 09:43 ET	Aug 3, 09:48 ET	NVDA	short	127	198.69	199.37	-86.31	-1.1	momentum	stop_loss
Aug 3, 10:07 ET	Aug 3, 10:07 ET	QQQ	long	18	692.22	692.21	-0.21	-0.0	rsi2_reversion	RSI(2) normalized to 80
Aug 3, 10:02 ET	Aug 3, 10:15 ET	MSFT	long	52	488.57	486.50	-107.64	-0.7	orb	Momentum faded (Close < VWAP)
Aug 3, 09:57 ET	Aug 3, 10:27 ET	NBIS	long	63.5	198.92	207.08	518.08	2.0	orb	Scaled out 50% at 2R
Aug 3, 09:36 ET	Aug 3, 10:32 ET	META	long	22	572.70	585.14	273.75	2.6	orb	Momentum faded (Close < VWAP)
Aug 3, 10:04 ET	Aug 3, 10:34 ET	AMD	long	27	470.90	478.36	201.42	1.3	orb	Scaled out 50% at 2R
Aug 3, 09:57 ET	Aug 3, 15:55 ET	NBIS	long	63.5	198.92	214.95	1018.04	3.9	orb	end of day
Aug 3, 10:04 ET	Aug 3, 15:55 ET	AMD	long	27	470.90	484.56	368.79	2.4	orb	end of day
Aug 4, 09:34 ET	Aug 4, 09:43 ET	QQQ	long	18	710.76	712.84	37.45	1.6	orb	Scaled out 50% at 2R
Aug 4, 09:38 ET	Aug 4, 09:45 ET	AAPL	short	85	302.80	303.87	-90.22	-0.6	momentum	Momentum faded (Close > VWAP)
Aug 4, 09:44 ET	Aug 4, 09:57 ET	MU	long	29	885.93	874.30	-337.33	-1.0	orb	stop_loss
Aug 4, 09:55 ET	Aug 4, 10:14 ET	SPY	long	16.5	763.38	764.47	17.89	1.3	orb	Scaled out 50% at 2R
Aug 4, 10:13 ET	Aug 4, 10:29 ET	NVDA	short	122	210.08	210.31	-27.95	-0.3	momentum	EMA9 crossed back above EMA20 -- momentum faded
Aug 4, 09:51 ET	Aug 4, 10:29 ET	SKHY	short	174	148.44	149.55	-193.07	-0.6	orb	Momentum faded (Close > VWAP)
Aug 4, 10:13 ET	Aug 4, 11:06 ET	MSFT	long	26	493.96	497.77	98.97	1.6	orb	Scaled out 50% at 2R
Aug 4, 09:34 ET	Aug 4, 15:55 ET	QQQ	long	18	710.76	723.49	229.11	10.0	orb	end of day
Aug 4, 09:55 ET	Aug 4, 15:55 ET	SPY	long	16.5	763.38	771.62	135.84	9.5	orb	end of day
Aug 4, 10:05 ET	Aug 4, 15:55 ET	AMD	long	50	515.23	524.72	474.35	2.2	news_breakout	end of day
Aug 4, 10:13 ET	Aug 4, 15:55 ET	MSFT	long	26	493.96	494.40	11.37	0.2	orb	end of day
Aug 5, 09:33 ET	Aug 5, 09:33 ET	QQQ	long	35	726.45	725.36	-37.99	-0.9	momentum	Momentum faded (Close < VWAP)
Aug 5, 09:32 ET	Aug 5, 09:38 ET	AAPL	short	84	308.09	306.31	149.39	0.7	momentum	take_profit
Aug 5, 09:52 ET	Aug 5, 10:02 ET	MU	long	28	920.18	910.82	-262.25	-1.0	orb	stop_loss
Aug 5, 10:04 ET	Aug 5, 10:06 ET	QQQ	short	35	725.15	726.97	-63.37	-1.1	momentum	stop_loss
Aug 5, 09:43 ET	Aug 5, 10:22 ET	TSLA	long	79	325.71	324.38	-105.07	-0.7	orb	Momentum faded (Close < VWAP)
Aug 5, 09:49 ET	Aug 5, 10:31 ET	MSFT	short	53	489.43	490.91	-78.76	-0.6	orb	Momentum faded (Close > VWAP)
Aug 5, 10:05 ET	Aug 5, 10:32 ET	NVDA	long	117	221.19	219.78	-165.34	-1.0	orb	stop_loss
Aug 6, 09:52 ET	Aug 6, 10:07 ET	MU	short	29	872.82	881.09	-239.85	-1.0	vwap_reversion	stop_loss
Aug 6, 09:53 ET	Aug 6, 10:14 ET	MSFT	long	52	495.98	493.70	-118.46	-0.8	orb	Momentum faded (Close < VWAP)
Aug 6, 09:54 ET	Aug 6, 10:19 ET	QQQ	long	18	715.35	718.20	51.27	1.7	orb	Scaled out 50% at 2R
Aug 6, 10:02 ET	Aug 6, 10:25 ET	NVDA	short	116	221.92	220.44	171.17	1.8	momentum	take_profit
Aug 6, 10:13 ET	Aug 6, 10:26 ET	SPY	long	33	771.84	770.84	-33.28	-1.2	orb	stop_loss
Aug 6, 10:51 ET	Aug 6, 10:57 ET	MU	short	28	892.93	900.07	-199.88	-1.0	vwap_reversion	stop_loss
Aug 6, 10:37 ET	Aug 6, 11:05 ET	NVDA	short	58.5	219.89	217.95	113.34	4.4	orb	Scaled out 50% at 2R
Aug 6, 10:53 ET	Aug 6, 11:20 ET	AAPL	short	41	312.98	311.50	60.48	1.8	orb	Scaled out 50% at 2R
Aug 6, 09:54 ET	Aug 6, 11:45 ET	QQQ	long	18	715.35	715.50	2.68	0.1	orb	Momentum faded (Close < VWAP)
Aug 6, 10:37 ET	Aug 6, 14:18 ET	NVDA	short	58.5	219.89	220.37	-28.55	-1.1	orb	stop_loss
Aug 6, 10:53 ET	Aug 6, 15:23 ET	AAPL	short	41	312.98	312.80	7.17	0.2	orb	Momentum faded (Close > VWAP)
Aug 7, 09:59 ET	Aug 7, 10:13 ET	QQQ	short	70	718.68	716.64	142.53	1.1	orb	take_profit
Aug 7, 09:58 ET	Aug 7, 10:16 ET	MU	short	14.5	869.36	850.41	274.72	2.1	orb	Scaled out 50% at 2R
Aug 7, 10:01 ET	Aug 7, 10:21 ET	MSFT	short	51	501.54	503.23	-86.24	-1.1	momentum	stop_loss
Aug 7, 10:34 ET	Aug 7, 10:34 ET	AAPL	long	82	314.82	314.15	-55.42	-1.1	orb	stop_loss
Aug 7, 10:31 ET	Aug 7, 10:50 ET	TSLA	long	39.5	327.38	330.36	118.04	1.8	orb	Scaled out 50% at 2R
Aug 7, 09:58 ET	Aug 7, 11:24 ET	MU	short	14.5	869.36	869.65	-4.32	-0.0	orb	Momentum faded (Close > VWAP)
Aug 7, 10:29 ET	Aug 7, 12:22 ET	NVDA	long	116	223.18	223.05	-15.57	-0.1	orb	Momentum faded (Close < VWAP)
Aug 7, 11:02 ET	Aug 7, 12:26 ET	SPY	long	33	772.86	771.98	-29.33	-1.2	orb	stop_loss
Aug 7, 10:31 ET	Aug 7, 12:27 ET	TSLA	long	39.5	327.38	328.57	47.16	0.7	orb	Momentum faded (Close < VWAP)
Aug 10, 09:32 ET	Aug 10, 09:33 ET	QQQ	long	35	722.94	722.30	-22.54	-0.4	momentum	EMA9 crossed back below EMA20 -- momentum faded
Aug 10, 09:32 ET	Aug 10, 09:35 ET	AMD	short	54	474.88	471.48	183.87	0.8	momentum	take_profit
Aug 10, 09:58 ET	Aug 10, 09:59 ET	AMD	long	54	475.17	475.83	36.17	0.2	rsi2_reversion	RSI(2) normalized to 80
Aug 10, 10:08 ET	Aug 10, 10:24 ET	AMD	long	53	480.89	477.71	-168.11	-1.0	orb	stop_loss
Aug 10, 10:13 ET	Aug 10, 10:24 ET	MU	short	29	890.62	873.30	502.19	2.4	vwap_reversion	take_profit
Aug 10, 10:01 ET	Aug 10, 10:26 ET	NVDA	short	58	222.05	220.49	89.99	1.9	orb	Scaled out 50% at 2R
Aug 10, 10:03 ET	Aug 10, 10:47 ET	SPY	long	16.5	773.88	774.77	14.69	1.2	orb	Scaled out 50% at 2R
Aug 10, 10:03 ET	Aug 10, 11:00 ET	SPY	long	16.5	773.88	773.36	-8.65	-0.7	orb	Momentum faded (Close < VWAP)
Aug 10, 10:01 ET	Aug 10, 15:55 ET	NVDA	short	58	222.05	217.74	249.52	5.3	orb	end of day
Aug 11, 09:33 ET	Aug 11, 09:40 ET	MU	long	29	873.40	863.94	-274.55	-1.0	momentum	stop_loss
Aug 11, 09:44 ET	Aug 11, 09:46 ET	TSLA	long	78	331.72	331.13	-45.43	-0.5	momentum	EMA9 crossed back below EMA20 -- momentum faded
Aug 11, 09:51 ET	Aug 11, 09:58 ET	SPY	short	33	772.68	773.56	-29.18	-1.1	orb	Momentum faded (Close > VWAP)
Aug 11, 09:49 ET	Aug 11, 10:35 ET	AAPL	short	85	305.87	306.77	-76.29	-0.8	orb	Momentum faded (Close > VWAP)
Aug 11, 11:36 ET	Aug 11, 11:45 ET	QQQ	short	36	719.08	719.95	-31.60	-1.2	orb	stop_loss
Aug 11, 12:40 ET	Aug 11, 12:43 ET	NVDA	short	118	219.15	219.08	7.95	0.3	rsi2_reversion	RSI(2) normalized to 11
Aug 12, 09:48 ET	Aug 12, 09:57 ET	MSFT	short	26	496.82	492.87	102.75	2.2	orb	Scaled out 50% at 2R
Aug 12, 09:52 ET	Aug 12, 10:02 ET	META	short	21.5	592.99	588.26	101.67	2.0	orb	Scaled out 50% at 2R
Aug 12, 10:00 ET	Aug 12, 10:07 ET	NVDA	long	116	223.72	222.67	-122.87	-1.0	orb	stop_loss
Aug 12, 10:04 ET	Aug 12, 10:10 ET	QQQ	short	36	724.17	725.51	-48.24	-1.1	momentum	stop_loss
Aug 12, 10:02 ET	Aug 12, 10:10 ET	AAPL	long	85	304.01	303.10	-77.04	-0.7	momentum	Momentum faded (Close < VWAP)
Aug 12, 09:48 ET	Aug 12, 10:13 ET	MSFT	short	26	496.82	496.09	19.02	0.4	orb	Momentum faded (Close > VWAP)
Aug 12, 09:57 ET	Aug 12, 10:18 ET	SPY	short	33	772.42	772.84	-14.16	-0.6	momentum	EMA9 crossed back above EMA20 -- momentum faded
Aug 12, 10:03 ET	Aug 12, 11:57 ET	NBIS	long	56.5	230.61	241.30	604.30	2.4	orb	Scaled out 50% at 2R
Aug 12, 09:52 ET	Aug 12, 15:55 ET	META	short	21.5	592.99	580.09	277.47	5.5	orb	end of day
Aug 12, 10:03 ET	Aug 12, 15:55 ET	NBIS	long	56.5	230.61	256.73	1475.92	5.7	orb	end of day
Aug 13, 09:53 ET	Aug 13, 10:04 ET	SPY	long	17	777.19	778.07	15.11	1.2	orb	Scaled out 50% at 2R
Aug 13, 10:08 ET	Aug 13, 10:22 ET	AAPL	long	46	304.84	304.14	-32.28	-1.1	orb	stop_loss
Aug 13, 10:06 ET	Aug 13, 10:29 ET	MSFT	long	53	499.17	498.35	-43.96	-0.7	orb	Momentum faded (Close < VWAP)
Aug 13, 09:50 ET	Aug 13, 10:30 ET	QQQ	long	18	730.45	732.81	42.52	1.8	orb	Scaled out 50% at 2R
Aug 13, 10:27 ET	Aug 13, 10:45 ET	MU	long	7	942.07	952.82	75.29	2.8	orb	Scaled out 50% at 2R
Aug 13, 09:53 ET	Aug 13, 10:50 ET	SPY	long	17	777.19	777.50	5.34	0.4	orb	Momentum faded (Close < VWAP)
Aug 13, 09:50 ET	Aug 13, 11:35 ET	QQQ	long	18	730.45	730.70	4.64	0.2	orb	Momentum faded (Close < VWAP)
Aug 13, 10:00 ET	Aug 13, 12:57 ET	TSLA	long	39.5	333.30	336.07	109.66	1.6	orb	Scaled out 50% at 2R
Aug 13, 10:27 ET	Aug 13, 15:35 ET	MU	long	7	942.07	954.96	90.23	3.3	orb	Momentum faded (Close < VWAP)
Aug 13, 10:00 ET	Aug 13, 15:55 ET	TSLA	long	39.5	333.30	338.95	223.40	3.2	orb	end of day
Aug 14, 09:34 ET	Aug 14, 09:36 ET	QQQ	short	36	733.22	732.53	24.96	0.6	momentum	take_profit
Aug 14, 09:46 ET	Aug 14, 09:48 ET	MU	long	27	971.03	965.12	-159.77	-1.0	momentum	stop_loss
Aug 14, 09:53 ET	Aug 14, 09:55 ET	META	short	44	596.20	598.43	-98.08	-1.1	momentum	stop_loss
Aug 14, 09:57 ET	Aug 14, 10:13 ET	TSLA	long	76	349.18	347.77	-107.11	-0.7	orb	Momentum faded (Close < VWAP)
Aug 14, 09:53 ET	Aug 14, 10:39 ET	AMD	long	26.5	500.79	509.51	231.16	1.8	orb	Scaled out 50% at 2R
Aug 14, 11:09 ET	Aug 14, 11:14 ET	MU	long	27	972.24	969.33	-78.79	-0.8	momentum	EMA9 crossed back below EMA20 -- momentum faded
Aug 14, 09:53 ET	Aug 14, 11:27 ET	AMD	long	26.5	500.79	499.80	-26.11	-0.2	orb	Momentum faded (Close < VWAP)
"""
df = pd.read_csv(io.StringIO(data), sep="\t")
print(f"Total trades: {len(df)}")
print(f"Total PnL: ${df['P&L'].sum():.2f}")
print(f"Win Rate: {len(df[df['P&L'] > 0]) / len(df):.1%}")

# Let's count trades by strategy
print(df.groupby("Strategy").agg({"P&L": "sum", "Exit": "count"}))
print(df.groupby("Strategy").agg({"P&L": "sum", "Exit": "count"}))
print("\nJul 2 Trades:")
print(df[df['Entry Time'].str.startswith('Jul 2,')][['Entry Time', 'Exit Time', 'Symbol', 'Side', 'Qty', 'P&L', 'Exit']].to_string())
