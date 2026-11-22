// What do we know about this module?
// Fork feature: counts of file transfers this process still has to finish, published in
// monitor-status.json ("transfers") so a status bar can show pending uploads and downloads.
module transferstatus;

// The counters are updated only by the thread that runs the transfer batch loops (the
// main thread), between batches, so they need no locking. A batch is 'threads' files.
long uploadsPending = 0;
long downloadsPending = 0;
// True from the moment the local watcher reports a change until the monitor has applied it.
// Changes wait in inotify batching (and 'inotify_delay') before they become counted uploads;
// this keeps a just-saved file from ever reading as "everything uploaded".
bool localChangesPending = false;

// Set by main.d while --monitor publishes its status; called after every change.
void delegate() transferStatusChanged = null;

enum TransferKind { upload, download }

private ref long counterFor(TransferKind kind) {
	return kind == TransferKind.upload ? uploadsPending : downloadsPending;
}

private void publish() {
	if (transferStatusChanged !is null) {
		transferStatusChanged();
	}
}

// 'count' files are about to be transferred
void transfersQueued(TransferKind kind, size_t count) {
	if (count == 0) return;
	counterFor(kind) += count;
	publish();
}

// 'count' queued files are finished: transferred, failed or skipped
void transfersFinished(TransferKind kind, size_t count) {
	if (count == 0) return;
	long* counter = &counterFor(kind);
	*counter = (*counter > count) ? *counter - count : 0;
	publish();
}

void setLocalChangesPending(bool pending) {
	if (localChangesPending == pending) return;
	localChangesPending = pending;
	publish();
}

// The main thread sees a local change only when the monitor loop waits for events. A long
// pass (a full scan true-up of a large drive can take most of an hour) never waits, so the
// changes saved meanwhile stayed invisible and the status read "nothing pending". The
// inotify worker thread therefore also raises this flag the moment the kernel reports a
// change; it stays raised until the main thread captures the inotify queue.
private shared bool localChangeSignalled = false;
// Main thread only: whether a status was published since the flag was raised.
private bool localChangeSignalPublished = false;

// Any thread: the local watcher has seen a change
void signalLocalChange() {
	import core.atomic : atomicStore;
	atomicStore(localChangeSignalled, true);
}

// The value published as 'local_changes_pending'
bool localChangesPendingNow() {
	import core.atomic : atomicLoad;
	return localChangesPending || atomicLoad(localChangeSignalled);
}

// Main thread, just before it reads the inotify queue: the signalled changes become part of
// the captured batch, which stays pending until it is applied (setLocalChangesPending(false)).
// A change signalled after this call raises the flag again.
void consumeLocalChangeSignal() {
	import core.atomic : atomicExchange;
	localChangeSignalPublished = false;
	if (atomicExchange(&localChangeSignalled, false)) {
		setLocalChangesPending(true);
	}
}

// Main thread, from long passes that do not return to the monitor loop: publish a raised
// flag once, so the status shows the waiting changes within one page of online data.
void publishLocalChangeSignal() {
	import core.atomic : atomicLoad;
	if (localChangeSignalPublished || !atomicLoad(localChangeSignalled)) return;
	localChangeSignalPublished = true;
	publish();
}

unittest {
	// Reset the module state this test touches (thread-local except the shared flag)
	localChangesPending = false;
	consumeLocalChangeSignal();
	localChangesPending = false;
	int published = 0;
	auto savedDelegate = transferStatusChanged;
	scope(exit) transferStatusChanged = savedDelegate;
	transferStatusChanged = delegate() { published++; };

	assert(!localChangesPendingNow());

	// A change reported by the worker thread while the main thread is busy
	signalLocalChange();
	assert(localChangesPendingNow());
	publishLocalChangeSignal();
	assert(published == 1);
	// Published once per raise, not once per page
	publishLocalChangeSignal();
	assert(published == 1);

	// Capture: the change is now in the batch and still pending
	consumeLocalChangeSignal();
	assert(localChangesPending);
	assert(localChangesPendingNow());

	// A change signalled during the apply survives the end of that apply
	signalLocalChange();
	setLocalChangesPending(false);
	assert(localChangesPendingNow());

	// The next capture and apply clear it
	consumeLocalChangeSignal();
	setLocalChangesPending(false);
	assert(!localChangesPendingNow());
	publishLocalChangeSignal();
	assert(published == 5);
}

// Fork feature: disk use of Files On-Demand content, measured by the cleanup pass that
// --monitor runs after every cycle (SyncEngine.runOnDemandAutoCleanup), published in
// monitor-status.json ("on_demand") for the bar's OneDrive panel. Main thread only.
bool onDemandUsageKnown = false;
long onDemandPinnedBytes = 0;   // files covered by 'pin_list' ("Always keep on this device")
long onDemandOpenedBytes = 0;   // files downloaded because they were opened: freed automatically
long onDemandOtherBytes = 0;    // other content: files made here, files downloaded before on-demand
long onDemandFreedFiles = 0;    // freed by the last cleanup pass
long onDemandFreedBytes = 0;
string onDemandLastCleanupAt = "";
