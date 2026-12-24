//! (1.2.6) The bodies that go to a pod and to a visitor. Neither is ever held in memory.

use super::conn::Busy;
use super::pool::{Connection, Pod};
use super::proxy;
use super::table::Open;
use super::wire::Gate;
use bytes::Bytes;
use hyper::body::{Body, Frame, Incoming, SizeHint};
use std::pin::Pin;
use std::sync::Arc;
use std::task::{Context, Poll, ready};

/// To a pod. A request that may be sent twice has none.
pub enum Sent {
    Nothing,
    /// And what holds it back while the pod is slow.
    Visitors(Incoming, Arc<Gate>),
}

impl Body for Sent {
    type Data = Bytes;
    type Error = hyper::Error;

    fn poll_frame(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
    ) -> Poll<Option<Result<Frame<Bytes>, hyper::Error>>> {
        match self.get_mut() {
            Sent::Nothing => Poll::Ready(None),
            Sent::Visitors(body, gate) => {
                ready!(gate.poll(cx));
                let frame = ready!(Pin::new(&mut *body).poll_frame(cx));
                if frame.is_none() || body.is_end_stream() {
                    gate.sent_all();
                }
                Poll::Ready(frame.map(|frame| frame.map(honest)))
            }
        }
    }

    fn is_end_stream(&self) -> bool {
        match self {
            Sent::Nothing => true,
            Sent::Visitors(body, _) => body.is_end_stream(),
        }
    }

    fn size_hint(&self) -> SizeHint {
        match self {
            Sent::Nothing => SizeHint::with_exact(0),
            Sent::Visitors(body, _) => body.size_hint(),
        }
    }
}

/// Trailers without what only the ingress may say.
fn honest(frame: Frame<Bytes>) -> Frame<Bytes> {
    match frame.into_trailers() {
        Ok(mut trailers) => {
            proxy::honest(&mut trailers);
            Frame::trailers(trailers)
        }
        Err(data) => data,
    }
}

/// To a visitor. The request is in progress until this is dropped.
pub struct Answered {
    body: Kind,
    /// Of the domain, if it is one of ours, and of the connection.
    _open: Option<Open>,
    busy: Busy,
}

pub enum Kind {
    Text(Option<Bytes>),
    Pods(PodsBody),
}

/// A pod's answer. It gives the connection back when it has all of it.
pub struct PodsBody {
    body: Incoming,
    from: Option<(Connection, Arc<Pod>)>,
}

impl PodsBody {
    pub fn new(body: Incoming, connection: Connection, pod: Arc<Pod>) -> Self {
        let mut body = PodsBody {
            body,
            from: Some((connection, pod)),
        };
        body.look_for_the_end();
        body
    }

    fn look_for_the_end(&mut self) {
        if self.body.is_end_stream()
            && let Some((connection, pod)) = self.from.take()
        {
            pod.take_back(connection);
        }
    }
}

impl Answered {
    pub fn new(body: Kind, open: Option<Open>, busy: Busy) -> Self {
        Answered {
            body,
            _open: open,
            busy,
        }
    }
}

impl Body for Answered {
    type Data = Bytes;
    type Error = hyper::Error;

    fn poll_frame(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
    ) -> Poll<Option<Result<Frame<Bytes>, hyper::Error>>> {
        let me = self.get_mut();
        match &mut me.body {
            Kind::Text(text) => Poll::Ready(text.take().map(|t| Ok(Frame::data(t)))),
            Kind::Pods(pods) => {
                ready!(me.busy.gate().poll(cx));
                let frame = Pin::new(&mut pods.body).poll_frame(cx);
                if let Poll::Ready(frame) = &frame {
                    match frame {
                        // It is of no more use.
                        Some(Err(_)) => pods.from = None,
                        _ => pods.look_for_the_end(),
                    }
                }
                frame
            }
        }
    }

    fn is_end_stream(&self) -> bool {
        match &self.body {
            Kind::Text(text) => text.is_none(),
            Kind::Pods(pods) => pods.body.is_end_stream(),
        }
    }

    fn size_hint(&self) -> SizeHint {
        match &self.body {
            Kind::Text(text) => SizeHint::with_exact(text.as_ref().map_or(0, Bytes::len) as u64),
            Kind::Pods(pods) => pods.body.size_hint(),
        }
    }
}
